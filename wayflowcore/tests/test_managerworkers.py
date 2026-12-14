# Copyright © 2025 Oracle and/or its affiliates.
#
# This software is under the Apache License 2.0
# (LICENSE-APACHE or http://www.apache.org/licenses/LICENSE-2.0) or Universal Permissive License
# (UPL) 1.0 (LICENSE-UPL or https://oss.oracle.com/licenses/upl), at your option.

import json
from typing import Annotated, Any, Optional, Tuple
from unittest.mock import patch

import anyio
import pytest

from wayflowcore._utils._templating_helpers import render_template
from wayflowcore.agent import DEFAULT_INITIAL_MESSAGE, Agent, CallerInputMode
from wayflowcore.executors._agentexecutor import (
    ITERATION_LIMIT_REACHED_MESSAGE,
    AgentConversationExecutor,
)
from wayflowcore.executors._agenticpattern_helpers import _SEND_MESSAGE_TOOL_NAME
from wayflowcore.executors.executionstatus import (
    FinishedStatus,
    ToolExecutionConfirmationStatus,
    ToolRequestStatus,
    UserMessageRequestStatus,
)
from wayflowcore.managerworkers import ManagerWorkers
from wayflowcore.messagelist import Message, MessageType
from wayflowcore.property import IntegerProperty, StringProperty
from wayflowcore.tools import ClientTool, ToolRequest, ToolResult, tool

from .test_swarm import (
    _get_agent_with_client_tool,
    _get_bwip_agent,
    _get_fooza_agent,
    _get_zbuk_agent,
    bwip_tool,
    fooza_tool,
    zbuk_tool,
)
from .testhelpers.dummy import DummyModel
from .testhelpers.patching import patch_llm
from .testhelpers.testhelpers import retry_test

_MANAGER_TOOL_CALL_TEMPLATE = """
{{thoughts}}

{"name": {{tool_name}}, "parameters": {{tool_params}}}
""".strip()


def _send_message(
    recipient_agent: Agent, message: Optional[str] = None, thoughts: Optional[str] = None
) -> Message:
    return Message(
        render_template(
            _MANAGER_TOOL_CALL_TEMPLATE,
            inputs=dict(
                thoughts=thoughts or "THOUGHTS",
                tool_name=_SEND_MESSAGE_TOOL_NAME,
                tool_params=json.dumps(
                    dict(message=message or "MESSAGE", recipient=recipient_agent.name)
                ),
            ),
        ),
        message_type=MessageType.AGENT,
    )


@pytest.mark.anyio
async def test_managerworkers_can_execute_conversations_concurrently():
    """Runtime manager tools must not leak from one conversation into another."""
    llm = DummyModel()
    worker = Agent(llm, name="worker", description="worker")
    managerworkers = ManagerWorkers(group_manager=llm, workers=[worker])

    first_execution_started = anyio.Event()
    second_execution_started = anyio.Event()
    execution_count = 0

    async def block_agent_execution(*args, **kwargs):
        nonlocal execution_count
        execution_count += 1
        if execution_count == 1:
            first_execution_started.set()
        else:
            second_execution_started.set()
        await anyio.sleep_forever()

    async def execute_conversation() -> None:
        await managerworkers.start_conversation().execute_async()

    with patch.object(AgentConversationExecutor, "execute_async", block_agent_execution):
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(execute_conversation)
            await first_execution_started.wait()

            task_group.start_soon(execute_conversation)
            await second_execution_started.wait()
            task_group.cancel_scope.cancel()

    assert managerworkers.manager_agent.tools == []


def test_managerworkers_raises_on_same_name_for_manager_and_worker(simple_math_agents_example):
    addition_agent, _ = simple_math_agents_example

    with pytest.raises(ValueError, match="Found agents with duplicated names"):
        ManagerWorkers(group_manager=addition_agent, workers=[addition_agent])


def test_managerworkers_raise_error_when_duplicate_names():
    llm = DummyModel()

    worker1 = Agent(llm, name="worker1", description="worker 1")
    worker2 = Agent(llm, name="worker2", description="worker 2")

    worker1.name = worker2.name

    with pytest.raises(ValueError, match="Found agents with duplicated names"):
        ManagerWorkers(workers=[worker1, worker2], group_manager=llm)


def test_managerworkers_raise_error_when_worker_list_is_empty():
    llm = DummyModel()

    with pytest.raises(ValueError, match="Cannot define a group with no worker agent"):
        ManagerWorkers(workers=[], group_manager=llm)


def test_manager_can_be_initialized_with_an_agent():
    llm = DummyModel()

    worker1 = Agent(llm, name="worker1", description="worker 1")
    worker2 = Agent(llm, name="worker2", description="worker 2")

    manager = Agent(llm, name="manager", description="manager")

    ManagerWorkers(workers=[worker1, worker2], group_manager=manager)


def test_manager_can_send_message_to_worker_and_worker_can_reply():
    llm = DummyModel()

    worker1 = Agent(llm, name="worker1", description="worker 1")
    worker2 = Agent(llm, name="worker2", description="worker 2")

    group = ManagerWorkers(workers=[worker1, worker2], group_manager=llm)

    llm.set_next_output(
        [
            _send_message(worker1, message="Hey worker 1", thoughts="sending message to worker 1"),
            "Hello manager!",
        ]
    )

    conversation = group.start_conversation()
    conversation.append_user_message("dummy")
    with pytest.raises(ValueError, match="Did you forget to set the output of the Dummy model"):
        conversation.execute()

    # subconversation of worker should contain the message from manager
    worker1_sub_conv = conversation.subconversations[worker1.name]
    worker1_first_message = worker1_sub_conv.message_list.messages[0]
    assert worker1_first_message.content == "Hey worker 1" and worker1_first_message.role == "user"

    # subconversation of worker should contain its own response
    worker1_last_message = worker1_sub_conv.get_last_message()
    assert (
        worker1_last_message.content == "Hello manager!"
        and worker1_last_message.role == "assistant"
    )

    # main conversation should contain worker's response as tool result
    last_message = conversation.get_last_message()
    assert last_message.tool_result.content == "Hello manager!" and last_message.role == "assistant"


@pytest.fixture
def simple_math_agents_example(remote_gemma_llm) -> Tuple[Agent, Agent, Agent]:
    llm = remote_gemma_llm
    addition_agent = Agent(
        name="addition_agent",
        description="Agent that can do additions",
        llm=llm,
        custom_instruction="You can do additions. Please use your tools if available",
    )
    multiplication_agent = Agent(
        name="multiplication_agent",
        description="Agent that can do multiplication",
        llm=llm,
        custom_instruction="You can do multiplication.Please use your tools if available.",
    )

    return (addition_agent, multiplication_agent)


def test_managerworkers_can_execute_with_initial_params_passed_in_start_conversation(
    remotely_hosted_llm, simple_math_agents_example
):
    """
    Failure rate:          1 out of 50
    Observed on:           2025-09-11
    Average success time:  2.22 seconds per successful attempt
    Average failure time:  1.95 seconds per failed attempt
    Max attempt:           3
    Justification:         (0.04 ** 3) ~= 5.7 / 100'000
    """
    addition_agent, multiplication_agent = simple_math_agents_example

    manager_agent = Agent(
        llm=remotely_hosted_llm,
        description="Manager agent",
        custom_instruction=(
            "You are a group manager. You are communicating with {{ USER }}"
            "Remember to say hi with the user name when the conversation first starts."
        ),
        name="manager_agent",
    )
    group = ManagerWorkers(
        workers=[addition_agent, multiplication_agent],
        group_manager=manager_agent,
    )

    conversation = group.start_conversation(
        messages=[Message(content="Please compute 3*4 + 2", message_type=MessageType.USER)],
        inputs={"USER": "Iris"},
        conversation_id="12345",
    )

    conversation.execute()

    # The first message must be not the default message as the init messages are passed.
    assert conversation.get_last_message().content != DEFAULT_INITIAL_MESSAGE
    assert conversation.conversation_id == "12345"


@retry_test(max_attempts=2)
def test_worker_with_client_tool_works_as_expected(remotely_hosted_llm) -> None:
    """
    Failure rate:          0 out of 100
    Observed on:           2025-12-11
    Average success time:  1.07 seconds per successful attempt
    Average failure time:  No time measurement
    Max attempt:           2
    Justification:         (0.01 ** 2) ~= 9.6 / 100'000
    """
    llm = remotely_hosted_llm
    dummy_llm = DummyModel()

    def _multiply_impl(a: int, b: int) -> int:
        return a * b

    def execute_client_tool_from_tool_request(tool_request: ToolRequest) -> Any:
        if tool_request.name == "multiply":
            return _multiply_impl(**tool_request.args)
        else:
            raise ValueError(f"Tool name {tool_request.name} is not recognized")

    multiply_tool = ClientTool(
        name="multiply",
        description="Return the result of multiplication between number a and b.",
        input_descriptors=[
            IntegerProperty("a", description="first required integer"),
            IntegerProperty("b", description="second required integer"),
        ],
    )

    multiplication_agent = Agent(
        name="multiplication_agent",
        description="Agent that can do multiplication",
        llm=llm,
        tools=[multiply_tool],
        custom_instruction="You can do multiplication.",
    )

    group = ManagerWorkers(group_manager=dummy_llm, workers=[multiplication_agent])

    dummy_llm.set_next_output(
        [_send_message(multiplication_agent, message="Please compute 2145 * 123")]
    )

    conversation = group.start_conversation()
    conversation.append_user_message("Dummy")

    status = conversation.execute()

    assert isinstance(status, ToolRequestStatus)

    tool_request = status.tool_requests[0]
    tool_result = execute_client_tool_from_tool_request(tool_request)
    conversation.append_tool_result(ToolResult(tool_result, tool_request.tool_request_id))

    with pytest.raises(ValueError, match="Did you forget to set the output of the Dummy model"):
        status = conversation.execute()


def test_worker_with_client_tool_with_confirmation_works_as_expected(remotely_hosted_llm) -> None:
    llm = remotely_hosted_llm
    dummy_llm = DummyModel()

    def _multiply_impl(a: int, b: int) -> int:
        return a * b

    def execute_client_tool_from_tool_request(tool_request: ToolRequest) -> Any:
        if tool_request.name == "multiply":
            return _multiply_impl(**tool_request.args)
        else:
            raise ValueError(f"Tool name {tool_request.name} is not recognized")

    multiply_tool = ClientTool(
        name="multiply",
        description="Return the result of multiplication between number a and b.",
        input_descriptors=[
            IntegerProperty("a", description="first required integer"),
            IntegerProperty("b", description="second required integer"),
        ],
        requires_confirmation=True,
    )

    multiplication_agent = Agent(
        name="multiplication_agent",
        description="Agent that can do multiplication",
        llm=llm,
        tools=[multiply_tool],
        custom_instruction="You can do multiplication.",
    )

    group = ManagerWorkers(group_manager=dummy_llm, workers=[multiplication_agent])

    dummy_llm.set_next_output(
        [_send_message(multiplication_agent, message="Please compute 2145 * 123")]
    )

    conversation = group.start_conversation()
    conversation.append_user_message("Dummy")

    status = conversation.execute()

    assert isinstance(status, ToolExecutionConfirmationStatus)
    status.confirm_tool_execution(tool_request=status.tool_requests[0])
    status = conversation.execute()
    assert isinstance(status, ToolRequestStatus)

    tool_request = status.tool_requests[0]
    tool_result = execute_client_tool_from_tool_request(tool_request)
    conversation.append_tool_result(ToolResult(tool_result, tool_request.tool_request_id))

    dummy_llm.set_next_output(["dummy assistant output"])
    status = conversation.execute()
    assert isinstance(status, UserMessageRequestStatus)


def test_worker_with_server_tool_execution_does_not_raise_errors(remotely_hosted_llm) -> None:
    dummy_llm = DummyModel()

    @tool
    def multiply(
        a: Annotated[int, "first required integer"], b: Annotated[int, "second required integer"]
    ) -> int:
        "Return the result of multiplication between number a and b."
        return a * b

    multiplication_agent = Agent(
        name="multiplication_agent",
        description="Agent that can do multiplication",
        llm=remotely_hosted_llm,
        tools=[multiply],
        custom_instruction="You can do multiplication.",
    )

    group = ManagerWorkers(group_manager=dummy_llm, workers=[multiplication_agent])

    dummy_llm.set_next_output(
        [_send_message(multiplication_agent, message="Please compute 2145 * 123")]
    )
    conversation = group.start_conversation()
    conversation.append_user_message("dummy")

    with pytest.raises(ValueError, match="Did you forget to set the output of the Dummy model"):
        conversation.execute()

    # Check tool request `multiply` existing in the message list of multiplication_agent
    subconversation = conversation.state.subconversations[multiplication_agent.name]

    assert any(
        message.tool_requests is not None for message in subconversation.message_list.messages
    )


def test_worker_ending_on_tool_result_returns_control_to_manager() -> None:
    """A worker that reaches its iteration limit after a tool result must not crash the group."""
    llm = DummyModel()
    worker = Agent(
        llm=llm,
        name="worker",
        description="worker",
        max_iterations=1,
    )
    group = ManagerWorkers(group_manager=llm, workers=[worker])
    conversation = group.start_conversation()
    conversation.append_user_message("delegate work")

    with patch_llm(
        llm,
        outputs=[
            [
                ToolRequest(
                    _SEND_MESSAGE_TOOL_NAME,
                    {"recipient": worker.name, "message": "do work"},
                    tool_request_id="delegate-to-worker",
                )
            ],
            [ToolRequest("missing_tool", {}, tool_request_id="worker-tool-call")],
            "final answer",
        ],
    ):
        status = conversation.execute()

    assert isinstance(status, UserMessageRequestStatus)
    assert status.message.content == "final answer"
    assert conversation.get_messages()[-2].tool_result is not None
    assert conversation.get_messages()[-2].tool_result.content == ITERATION_LIMIT_REACHED_MESSAGE


def test_manager_with_server_tool_execution_does_not_raise_errors():
    llm = DummyModel()

    @tool
    def say_hello(user_name: Annotated[str, "Name of user"]) -> str:
        "Return a hello message including user name"
        return f"Hello {user_name}!"

    manager_agent = Agent(name="manager", description="manager agent", tools=[say_hello], llm=llm)
    worker = Agent(name="worker", description="worker", llm=llm)

    group = ManagerWorkers(workers=[worker], group_manager=manager_agent)

    llm.set_next_output(
        [
            Message(
                render_template(
                    _MANAGER_TOOL_CALL_TEMPLATE,
                    inputs=dict(
                        thoughts="",
                        tool_name="say_hello",
                        tool_params={"user_name": "Iris"},
                    ),
                ),
                message_type=MessageType.AGENT,
            ),
            "Dummy",
        ]
    )

    conversation = group.start_conversation()
    conversation.append_user_message("Dummy")
    status = conversation.execute()

    assert isinstance(status, UserMessageRequestStatus)


def test_manager_with_client_tool_execution_works_as_expected():
    llm = DummyModel()

    def _say_hello(user_name: str) -> str:
        return f"Hello {user_name}!"

    def execute_client_tool_from_tool_request(tool_request: ToolRequest) -> Any:
        if tool_request.name == "say_hello":
            return _say_hello(**tool_request.args)
        else:
            raise ValueError(f"Tool name {tool_request.name} is not recognized")

    hello_tool = ClientTool(
        name="say_hello",
        description="Return a hello message including user name",
        input_descriptors=[
            StringProperty("user_name", description="user name"),
        ],
    )

    manager_agent = Agent(
        name="manager_agent",
        description="manager_agent",
        llm=llm,
        tools=[hello_tool],
    )
    worker = Agent(name="worker", description="worker", llm=llm)

    group = ManagerWorkers(group_manager=manager_agent, workers=[worker])

    llm.set_next_output(
        [
            Message(
                render_template(
                    _MANAGER_TOOL_CALL_TEMPLATE,
                    inputs=dict(
                        thoughts="",
                        tool_name="say_hello",
                        tool_params={"user_name": "Iris"},
                    ),
                ),
                message_type=MessageType.AGENT,
            ),
        ]
    )

    conversation = group.start_conversation()
    conversation.append_user_message("Dummy")

    status = conversation.execute()

    assert isinstance(status, ToolRequestStatus)

    tool_request = status.tool_requests[0]
    tool_result = execute_client_tool_from_tool_request(tool_request)
    conversation.append_tool_result(ToolResult(tool_result, tool_request.tool_request_id))

    with pytest.raises(ValueError, match="Did you forget to set the output of the Dummy model"):
        status = conversation.execute()


def test_manager_with_client_tool_with_confirmation_execution_works_as_expected():
    llm = DummyModel()

    def _say_hello(user_name: str) -> str:
        return f"Hello {user_name}!"

    def execute_client_tool_from_tool_request(tool_request: ToolRequest) -> Any:
        if tool_request.name == "say_hello":
            return _say_hello(**tool_request.args)
        else:
            raise ValueError(f"Tool name {tool_request.name} is not recognized")

    hello_tool = ClientTool(
        name="say_hello",
        description="Return a hello message including user name",
        input_descriptors=[
            StringProperty("user_name", description="user name"),
        ],
        requires_confirmation=True,
    )

    manager_agent = Agent(
        name="manager_agent",
        description="manager_agent",
        llm=llm,
        tools=[hello_tool],
    )
    worker = Agent(name="worker", description="worker", llm=llm)

    group = ManagerWorkers(group_manager=manager_agent, workers=[worker])

    llm.set_next_output(
        [
            Message(
                render_template(
                    _MANAGER_TOOL_CALL_TEMPLATE,
                    inputs=dict(
                        thoughts="",
                        tool_name="say_hello",
                        tool_params={"user_name": "Iris"},
                    ),
                ),
                message_type=MessageType.AGENT,
            ),
        ]
    )

    conversation = group.start_conversation()
    conversation.append_user_message("Dummy")

    status = conversation.execute()
    assert isinstance(status, ToolExecutionConfirmationStatus)
    status.confirm_tool_execution(tool_request=status.tool_requests[0])
    status = conversation.execute()
    assert isinstance(status, ToolRequestStatus)

    tool_request = status.tool_requests[0]
    tool_result = execute_client_tool_from_tool_request(tool_request)
    conversation.append_tool_result(ToolResult(tool_result, tool_request.tool_request_id))

    llm.set_next_output(["dummy assistant output"])
    status = conversation.execute()
    assert isinstance(status, UserMessageRequestStatus)


def test_managerworkers_execution_does_not_raise_errors(
    simple_math_agents_example, remotely_hosted_llm
):
    llm = remotely_hosted_llm
    addition_agent, multiplication_agent = simple_math_agents_example

    group = ManagerWorkers(group_manager=llm, workers=[addition_agent, multiplication_agent])

    conversation = group.start_conversation()
    conversation.append_user_message("Please compute 2*2 + 1")
    conversation.execute()


@tool(requires_confirmation=True, description_mode="only_docstring")
def check_name_in_db_tool(name: str) -> str:
    """Check if a name is present in the database"""
    return "This name is present in the database"


@retry_test(max_attempts=3)
def test_managerworkers_execution_works_with_servertool_confirmation(big_llama):
    """
    Failure rate:          0 out of 50
    Observed on:           2026-07-23
    Average success time:  8.34 seconds per successful attempt
    Average failure time:  No time measurement
    Max attempt:           3
    Justification:         (0.02 ** 3) ~= 0.7 / 100'000
    """
    llm = big_llama
    agent = Agent(
        llm=llm,
        tools=[check_name_in_db_tool],
        name="check_name_in_db_agent",
        description="A helpful agent that has access to a tool which check if a given name is present in database.",
        custom_instruction="You should only use one tool at a time. Only use the talk_to_user tool to ask the user questions, not to inform them about your next action. Don't talk to the user unless reporting on the requested tasks.",
    )

    group = ManagerWorkers(group_manager=llm, workers=[agent])

    conversation = group.start_conversation()
    conversation.append_user_message(
        "Is the name Bob present in the database? Ask your agents if needed"
    )
    status = conversation.execute()
    assert isinstance(status, ToolExecutionConfirmationStatus)
    assert len(status.tool_requests) == 1
    req = status.tool_requests[0]
    assert req.name == "check_name_in_db_tool"
    # Confirm the tool execution
    status.confirm_tool_execution(tool_request=req)
    status2 = conversation.execute()
    # Should result in a user message request or final status
    assert isinstance(status2, UserMessageRequestStatus) or isinstance(status2, FinishedStatus)

    conversation = group.start_conversation()
    conversation.append_user_message(
        "Is the name Alice present in the database? Ask your agents if needed"
    )
    status = conversation.execute()
    assert isinstance(status, ToolExecutionConfirmationStatus)
    assert len(status.tool_requests) == 1
    status.reject_tool_execution(
        tool_request=status.tool_requests[0], reason="Access Denied, Do not try again"
    )
    status2 = conversation.execute()
    # Should result in a user message request or final status
    assert isinstance(status2, UserMessageRequestStatus) or isinstance(status2, FinishedStatus)


def test_multiple_tool_calling_with_nested_client_tool_request_does_not_raise_error(
    vllm_responses_llm,
):
    llm = vllm_responses_llm

    agent_with_client_tool = _get_agent_with_client_tool(llm)
    fooza_agent = _get_fooza_agent(llm)

    group = ManagerWorkers(group_manager=llm, workers=[agent_with_client_tool, fooza_agent])

    conv = group.start_conversation(
        messages="Check if the name Alice is present in the database and compute the result of fooza(4, 2)"
    )

    multiple_tool_requests = [
        ToolRequest(
            name="send_message",
            args={
                "recipient": "check_name_in_db_agent",
                "message": "Check if the name Alice is present in the database",
            },
            tool_request_id="send_message_1",
        ),
        ToolRequest(
            name="send_message",
            args={"recipient": "fooza_agent", "message": "Compute fooza(4,2)"},
            tool_request_id="send_message_2",
        ),
    ]
    client_tool_request = [
        ToolRequest(
            name="check_name_in_db_tool",
            args={"name": "Alice"},
            tool_request_id="client_tool",
        )
    ]

    with patch_llm(
        llm,
        outputs=[
            multiple_tool_requests,  # output from manager
            client_tool_request,  # output from agent_with_client_tool
            "agent_with_client_tool_answers",
            "fooza_agent_answers",
            "manager_answers",
        ],
    ):
        status = conv.execute()
        assert isinstance(status, ToolRequestStatus)  # yielding from agent_with_client_tool
        assert len(status.tool_requests) == 1
        assert status.tool_requests[0].name == "check_name_in_db_tool"

        status.submit_tool_result(
            ToolResult(
                content="The name Alice is present in the database", tool_request_id="client_tool"
            )
        )
        status_2 = conv.execute()
        assert isinstance(status_2, UserMessageRequestStatus)  # yielding from manager
        assert conv.get_last_message().content == "manager_answers"


def test_multiple_tool_calls_including_client_tool_can_be_executed(vllm_responses_llm):
    llm = vllm_responses_llm

    agent_with_client_tool = _get_agent_with_client_tool(llm)
    fooza_agent = _get_fooza_agent(llm)

    group = ManagerWorkers(
        group_manager=agent_with_client_tool,
        workers=[fooza_agent],
    )

    conv = group.start_conversation(
        messages="Check if the name Alice is present in the database and compute the result of fooza(4, 2)"
    )

    multiple_tool_requests = [
        ToolRequest(
            name="check_name_in_db_tool",
            args={"name": "Alice"},
            tool_request_id="client_tool",
        ),
        ToolRequest(
            name="send_message",
            args={"recipient": "fooza_agent", "message": "Compute fooza(4,2)"},
            tool_request_id="send_message",
        ),
    ]

    with patch_llm(
        llm,
        outputs=[
            multiple_tool_requests,  # output from manager agent (i.e. agent_with_client_tool)
            "fooza_answers_to_main_agent",
            "manager_answers_to_user",
        ],
    ):
        status = conv.execute()
        assert isinstance(status, ToolRequestStatus)  # yielding from manager
        assert len(status.tool_requests) == 1  # the send_message should not appear in the status
        assert status.tool_requests[0].name == "check_name_in_db_tool"
        status.submit_tool_result(
            ToolResult(
                content="The name Alice is present in the database", tool_request_id="client_tool"
            )
        )

        status_2 = conv.execute()
        assert isinstance(status_2, UserMessageRequestStatus)
        assert conv.get_last_message().content == "manager_answers_to_user"


def test_multiple_tool_calls_including_server_tool_can_be_executed(vllm_responses_llm):
    llm = vllm_responses_llm

    fooza_agent = _get_fooza_agent(llm)
    bwip_agent = _get_bwip_agent(llm)

    group = ManagerWorkers(
        group_manager=fooza_agent,
        workers=[bwip_agent],
    )
    prompt = "Compute bwip(4,2) fooza(4,3) and bwip(4,5)"
    conv = group.start_conversation(messages=prompt)

    multiple_tool_requests = [
        ToolRequest(
            name="send_message",
            args={
                "recipient": "bwip_agent",
                "message": "calculate bwip(4,2)",
            },
        ),
        ToolRequest(
            name="fooza_tool",
            args={"a": 4, "b": 3},
        ),
        ToolRequest(
            name="send_message",
            args={
                "recipient": "bwip_agent",
                "message": "calculate bwip(4,5)",
            },
        ),
    ]
    with patch_llm(
        llm,
        outputs=[
            multiple_tool_requests,  # fooza's output
            "bwip answers to fooza",
            "bwip answers to second fooza call",
            "fooza answers to user",
        ],
    ):
        status = conv.execute()
        assert isinstance(status, UserMessageRequestStatus)
        messages = conv.get_messages()
        assert messages[0].content == prompt
        assert messages[1].tool_requests[0].name == "send_message"
        assert messages[1].tool_requests[0].args["recipient"] == "bwip_agent"
        assert messages[1].tool_requests[1].name == "fooza_tool"
        assert messages[1].tool_requests[2].name == "send_message"
        assert messages[1].tool_requests[2].args["recipient"] == "bwip_agent"
        assert messages[2].content == "bwip answers to fooza"
        assert messages[3].content == "16"  # Fooza tool
        assert messages[4].content == "bwip answers to second fooza call"
        assert messages[5].content == "fooza answers to user"


def test_multiple_tool_calls_including_with_nonexistent_tools(vllm_responses_llm):
    llm = vllm_responses_llm

    fooza_agent = _get_fooza_agent(llm)
    bwip_agent = _get_bwip_agent(llm)

    group = ManagerWorkers(
        group_manager=fooza_agent,
        workers=[bwip_agent],
    )

    conv = group.start_conversation(messages="Compute bwip(4,2), fooza(4,3)")

    fooza_tool_requests = [
        ToolRequest(
            name="send_message",
            args={
                "recipient": "bwip_agent",
                "message": "calculate bwip(4,2)",
            },
        ),
        ToolRequest(
            name="fooza_tool",
            args={"a": 4, "b": 3},
        ),
    ]

    bwip_tool_requests = [
        ToolRequest(
            name="bwip_tool",
            args={"a": 4, "b": 2},
        ),
        ToolRequest(
            name="non_existent_tool",
            args={"a": 4, "b": 3},
        ),
    ]

    with patch_llm(
        llm,
        outputs=[
            fooza_tool_requests,
            bwip_tool_requests,
            "bwip answers to fooza",
            "fooza answers to user",
        ],
    ):
        status = conv.execute()
        assert isinstance(status, UserMessageRequestStatus)
        assert conv.get_last_message().content == "fooza answers to user"
        tool_result_messages = [
            m
            for m in conv.state.subconversations["bwip_agent"].get_messages()
            if m.tool_result is not None
        ]
        assert (
            "Tool named non_existent_tool is not in the list of available tools."
            in tool_result_messages[-1].tool_result.content
        )


@retry_test(max_attempts=4)
def test_managerworkers_can_do_multiple_tool_calling_when_appropriate(vllm_responses_llm):
    """
    Failure rate:          2 out of 50
    Observed on:           2026-07-21
    Average success time:  5.38 seconds per successful attempt
    Average failure time:  6.00 seconds per failed attempt
    Max attempt:           4
    Justification:         (0.06 ** 4) ~= 1.1 / 100'000
    """
    llm = vllm_responses_llm

    fooza_agent = _get_fooza_agent(llm)
    bwip_agent = _get_bwip_agent(llm)
    zbuk_agent = _get_zbuk_agent(llm)

    group = ManagerWorkers(
        group_manager=llm,
        workers=[fooza_agent, bwip_agent, zbuk_agent],
    )

    conv = group.start_conversation(
        messages="Compute the result of fooza(4, 2) + bwip(4, 5) + zbuk(5, 6). You should call multiple tools at once for this task."
    )

    conv.execute()

    expected_tool_requests = [
        ("send_message", {"recipient": "fooza_agent"}),
        ("send_message", {"recipient": "bwip_agent"}),
        ("send_message", {"recipient": "zbuk_agent"}),
    ]

    second_message = conv.get_messages()[1]

    assert len(second_message.tool_requests) == 3

    for tool_request, (expected_tool_name, expected_params) in zip(
        second_message.tool_requests,
        expected_tool_requests,
        strict=True,
    ):
        assert tool_request.name == expected_tool_name
        for k, v in expected_params.items():
            assert tool_request.args[k] == v

    assert "30" in conv.get_last_message().content


def _setup_managerworkers_for_multiple_tool_calling(vllm_responses_llm, raise_exceptions):
    llm = vllm_responses_llm

    fooza_agent = _get_fooza_agent(
        llm, raise_exception_tool=True, raise_exceptions=raise_exceptions
    )
    bwip_agent = _get_bwip_agent(llm)
    zbuk_agent = _get_zbuk_agent(llm)

    group = ManagerWorkers(
        group_manager=fooza_agent,
        workers=[bwip_agent, zbuk_agent],
    )

    conv = group.start_conversation(
        messages="Compute the result of fooza(4, 2) + bwip(4, 5) + zbuk(5, 6). You should call multiple tools at once for this task. If you are unable to obtain a complete result, return the partial result instead."
    )

    return conv


@retry_test(max_attempts=3)
def test_managerworkers_can_do_multiple_tool_calling_with_tool_raising_exception_raises_error(
    vllm_responses_llm,
):
    """
    Failure rate:          0 out of 20
    Observed on:           2026-01-27
    Average success time:  3.07 seconds per successful attempt
    Average failure time:  No time measurement
    Max attempt:           3
    Justification:         (0.05 ** 3) ~= 9.4 / 100'000
    """
    conv = _setup_managerworkers_for_multiple_tool_calling(
        vllm_responses_llm, raise_exceptions=True
    )
    with pytest.raises(ValueError, match="Cannot compute result using fooza tool."):
        conv.execute()


@retry_test(max_attempts=6)
def test_managerworkers_can_do_multiple_tool_calling_with_tool_raising_exception_does_not_raise_error(
    vllm_responses_llm,
):
    """
    Failure rate:          3 out of 20
    Observed on:           2026-01-27
    Average success time:  8.40 seconds per successful attempt
    Average failure time:  8.56 seconds per failed attempt
    Max attempt:           6
    Justification:         (0.18 ** 6) ~= 3.6 / 100'000
    """
    conv = _setup_managerworkers_for_multiple_tool_calling(
        vllm_responses_llm, raise_exceptions=False
    )
    conv.execute()
    result = bwip_tool.func(4, 5) + zbuk_tool.func(5, 6)
    assert str(result) in conv.get_last_message().content


@retry_test(max_attempts=4)
def test_managerworkers_without_user_input_can_execute_as_expected(vllm_responses_llm):
    """
    Failure rate:          2 out of 50
    Observed on:           2025-12-24
    Average success time:  6.49 seconds per successful attempt
    Average failure time:  4.43 seconds per failed attempt
    Max attempt:           4
    Justification:         (0.06 ** 4) ~= 1.1 / 100'000
    """
    llm = vllm_responses_llm

    fooza_agent = _get_fooza_agent(llm)
    bwip_agent = _get_bwip_agent(llm)

    group = ManagerWorkers(
        group_manager=llm,
        workers=[fooza_agent, bwip_agent],
        output_descriptors=[
            IntegerProperty("result", description="The result of the user request")
        ],
        caller_input_mode=CallerInputMode.NEVER,
    )

    conv = group.start_conversation(messages="Compute the result of fooza(4, 2) + bwip(4, 5)")
    status = conv.execute()
    assert isinstance(status, FinishedStatus)

    assert status.output_values["result"] == 13


def test_two_level_managerworkers_with_mock_outputs(vllm_responses_llm):
    llm = vllm_responses_llm
    worker_1 = _get_bwip_agent(llm)
    sub_worker = _get_fooza_agent(llm)
    worker_2 = ManagerWorkers(
        group_manager=Agent(
            llm=llm,
            custom_instruction="You are a second-level manager. Use your worker fooza for related work.",
        ),
        workers=[sub_worker],
        name="worker_2",
        description="worker 2",
    )
    group = ManagerWorkers(
        group_manager=Agent(
            llm=llm,
            custom_instruction="You are a first-level manager. Use your workers for related computations.",
        ),
        workers=[worker_1, worker_2],
        name="first_level_group",
        description="First level group",
    )
    conv = group.start_conversation(messages="Compute the result of fooza(4, 2) and bwip(4,5)")
    ###
    ###
    ###          manager
    ###         |      |
    ###  worker_1     worker_2
    ###                   |
    ###               sub_worker
    ###
    with patch_llm(
        llm,
        outputs=[
            [
                ToolRequest(
                    name="send_message",
                    args={"recipient": "worker_2", "message": "calculate fooza(4,2)"},
                ),
                ToolRequest(
                    name="send_message",
                    args={"recipient": "bwip_agent", "message": "calculate bwip(4,5)"},
                ),
            ],  # multiple tool requests of first-level manager
            [
                ToolRequest(
                    name="send_message",
                    args={"recipient": "fooza_agent", "message": "calculate fooza(4,2)"},
                )
            ],  # tool request of the second-level manager
            [
                ToolRequest(name="fooza_tool", args={"a": 4, "b": 2})
            ],  # tool request of the subworker
            "fooza agent answers to second-level manager",
            "worker 2 (second-level manager) answers to first-level manager",
            [ToolRequest(name="bwip_tool", args={"a": 4, "b": 5})],
            "bwip agent answers to first-level manager",
            "first-level manager answers to user",
        ],
    ):
        status = conv.execute()
        assert isinstance(status, UserMessageRequestStatus)
        assert conv.get_last_message().content == "first-level manager answers to user"


@pytest.mark.skip(reason="The shared vLLM model exhausts its output budget in this test")
@retry_test(max_attempts=4)
def test_two_level_managerworkers_with_llms(vllm_responses_llm):
    """
    Failure rate:          1 out of 20
    Observed on:           2026-01-28
    Average success time:  9.02 seconds per successful attempt
    Average failure time:  11.81 seconds per failed attempt
    Max attempt:           4
    Justification:         (0.09 ** 4) ~= 6.8 / 100'000
    """
    llm = vllm_responses_llm

    worker_1 = _get_bwip_agent(llm)

    sub_worker = _get_fooza_agent(llm)
    worker_2 = ManagerWorkers(
        group_manager=Agent(
            llm=llm,
            custom_instruction="You are a second-level manager. Use your worker fooza for related work.",
        ),
        workers=[sub_worker],
        name="worker_2",
        description="worker 2",
    )

    group = ManagerWorkers(
        group_manager=Agent(
            llm=llm,
            custom_instruction="You are a first-level manager. Use your workers for fooza and bwip for related computations.",
        ),
        workers=[worker_1, worker_2],
        name="first_level_group",
        description="First level group",
    )

    conv = group.start_conversation(
        messages="Compute the result of fooza(4, 2) and add it with bwip(4,5)"
    )
    ###
    ###
    ###          manager
    ###         |      |
    ###  worker_1     worker_2
    ###                   |
    ###               sub_worker
    ###
    status = conv.execute()
    assert isinstance(status, UserMessageRequestStatus)
    ans = fooza_tool.func(4, 2) + bwip_tool.func(4, 5)
    assert str(ans) in conv.get_last_message().content


def test_three_level_managerworkers_with_mock_outputs(vllm_responses_llm):
    llm = vllm_responses_llm

    fooza_agent = _get_fooza_agent(llm)
    bwip_agent = _get_bwip_agent(llm)
    zbuk_agent = _get_zbuk_agent(llm)

    third_level_group = ManagerWorkers(
        group_manager=Agent(
            llm=llm,
            custom_instruction="You are a third-level manager. Use your worker fooza for related work.",
        ),
        workers=[fooza_agent],
        name="third_level_group",
        description="Third level group",
    )
    second_level_group = ManagerWorkers(
        group_manager=Agent(
            llm=llm,
            custom_instruction="You are a second-level manager. Use your third-level group for related work.",
        ),
        workers=[third_level_group],
        name="second_level_group",
        description="Second level group",
    )
    first_level_group = ManagerWorkers(
        group_manager=Agent(
            llm=llm,
            custom_instruction="You are a first-level manager. Use your workers for related computations.",
        ),
        workers=[second_level_group, bwip_agent, zbuk_agent],
        name="first_level_group",
        description="First level group",
    )

    conv = first_level_group.start_conversation(
        messages="Compute the result of fooza(4, 2), bwip(4,5), and zbuk(5,6)"
    )
    ###
    ###
    ###              manager
    ###             |         |      |
    ### second_level_group  worker_1  worker_2
    ###        |
    ### third_level_group
    ###        |
    ###    sub_worker
    ###
    with patch_llm(
        llm,
        outputs=[
            [
                ToolRequest(
                    name="send_message",
                    args={"recipient": "second_level_group", "message": "calculate fooza(4,2)"},
                ),
                ToolRequest(
                    name="send_message",
                    args={"recipient": "bwip_agent", "message": "calculate bwip(4,5)"},
                ),
                ToolRequest(
                    name="send_message",
                    args={"recipient": "zbuk_agent", "message": "calculate zbuk(5,6)"},
                ),
            ],  # multiple tool requests of first-level manager
            [
                ToolRequest(
                    name="send_message",
                    args={"recipient": "third_level_group", "message": "calculate fooza(4,2)"},
                )
            ],  # tool request of the second-level manager
            [
                ToolRequest(
                    name="send_message",
                    args={"recipient": "fooza_agent", "message": "calculate fooza(4,2)"},
                )
            ],  # tool request of the third-level manager
            [ToolRequest(name="fooza_tool", args={"a": 4, "b": 2})],
            "fooza agent answers to third-level manager",
            "third-level manager answers to second-level manager",
            "second-level manager answers to first-level manager",
            [ToolRequest(name="bwip_tool", args={"a": 4, "b": 5})],
            "bwip agent answers to first-level manager",
            [ToolRequest(name="zbuk_tool", args={"a": 5, "b": 6})],
            "zbuk agent answers to first-level manager",
            "first-level manager answers to user",
        ],
    ):
        status = conv.execute()
        assert isinstance(status, UserMessageRequestStatus)
        assert conv.get_last_message().content == "first-level manager answers to user"


@retry_test(max_attempts=6)
def test_three_level_managerworkers_with_llms(vllm_responses_llm):
    """
    Failure rate:          4 out of 20
    Observed on:           2026-06-01
    Average success time:  26.55 seconds per successful attempt
    Average failure time:  13.90 seconds per failed attempt
    Max attempt:           6
    Justification:         (0.20 ** 6) ~= 6.4 / 100'000
    """
    llm = vllm_responses_llm
    llm.generation_config.max_tokens = 4096

    fooza_agent = _get_fooza_agent(llm)
    bwip_agent = _get_bwip_agent(llm)
    zbuk_agent = _get_zbuk_agent(llm)

    third_level_group = ManagerWorkers(
        group_manager=Agent(
            llm=llm,
            custom_instruction="You are a third-level manager. Use your worker fooza for related work.",
        ),
        workers=[fooza_agent],
        name="third_level_group",
        description="Third level group",
    )
    second_level_group = ManagerWorkers(
        group_manager=Agent(
            llm=llm,
            custom_instruction=(
                "You are a second-level manager. Use your third-level group for fooza related work. "
                "Do not answer before you have received the fooza result."
            ),
        ),
        workers=[third_level_group],
        name="second_level_group",
        description="Second level group",
    )
    first_level_group = ManagerWorkers(
        group_manager=Agent(
            llm=llm,
            custom_instruction=(
                "You are a first-level manager. Use your workers for fooza, bwip, zbuk related computations. "
                "Delegate fooza to second_level_group, bwip to bwip_agent, and zbuk to zbuk_agent. "
                "Do not answer the user until you have received all three results. "
                "Your final answer to the user must include only the combined numeric result."
            ),
        ),
        workers=[second_level_group, bwip_agent, zbuk_agent],
        name="first_level_group",
        description="First level group",
    )

    conv = first_level_group.start_conversation(
        messages="Compute the result of fooza(4, 2) and add it with bwip(4,5) and zbuk(5,6)"
    )
    ###
    ###
    ###              manager
    ###             |         |      |
    ### second_level_group  worker_1  worker_2
    ###        |
    ### third_level_group
    ###        |
    ###    sub_worker
    ###
    status = conv.execute()
    assert isinstance(status, UserMessageRequestStatus)
    ans = fooza_tool.func(4, 2) + bwip_tool.func(4, 5) + zbuk_tool.func(5, 6)
    assert str(ans) in conv.get_last_message().content


def test_linear_chain_managerworkers_with_mock_outputs(vllm_responses_llm):
    llm = vllm_responses_llm

    fooza_agent = _get_fooza_agent(llm)
    bwip_agent = _get_bwip_agent(llm)
    zbuk_agent = _get_zbuk_agent(llm)

    # Linear chain: each level delegates to the next in a strict hierarchy
    third_level_group = ManagerWorkers(
        group_manager=Agent(
            llm=llm,
            custom_instruction="You are a third-level manager. Use your worker fooza for related work.",
        ),
        workers=[fooza_agent],
        name="third_level_group",
        description="Third level group",
    )
    second_level_group = ManagerWorkers(
        group_manager=Agent(
            llm=llm,
            custom_instruction="You are a second-level manager. Use your workers for related computations.",
        ),
        workers=[third_level_group, zbuk_agent],
        name="second_level_group",
        description="Second level group",
    )
    first_level_group = ManagerWorkers(
        group_manager=Agent(
            llm=llm,
            custom_instruction="You are a first-level manager. Use your workers for related computations.",
        ),
        workers=[second_level_group, bwip_agent],
        name="first_level_group",
        description="First level group",
    )

    conv = first_level_group.start_conversation(
        messages="Compute the result of fooza(4, 2), bwip(4,5), and zbuk(5,6)"
    )
    ###
    ###
    ###          manager
    ###             |
    ### second_level_group
    ###        |          |
    ### third_level_group  worker_2
    ###        |
    ###    worker_1
    ###
    with patch_llm(
        llm,
        outputs=[
            [
                ToolRequest(
                    name="send_message",
                    args={
                        "recipient": "second_level_group",
                        "message": "calculate fooza(4,2) and zbuk(5,6)",
                    },
                ),
                ToolRequest(
                    name="send_message",
                    args={"recipient": "bwip_agent", "message": "calculate bwip(4,5)"},
                ),
            ],  # tool requests of first-level manager
            [
                ToolRequest(
                    name="send_message",
                    args={"recipient": "third_level_group", "message": "calculate fooza(4,2)"},
                ),
                ToolRequest(
                    name="send_message",
                    args={"recipient": "zbuk_agent", "message": "calculate zbuk(5,6)"},
                ),
            ],  # tool requests of second-level manager
            [
                ToolRequest(
                    name="send_message",
                    args={"recipient": "fooza_agent", "message": "calculate fooza(4,2)"},
                )
            ],  # tool request of third-level manager
            [ToolRequest(name="fooza_tool", args={"a": 4, "b": 2})],
            "fooza agent answers to third-level manager",
            "third-level manager answers to second-level manager",
            [ToolRequest(name="zbuk_tool", args={"a": 5, "b": 6})],
            "zbuk agent answers to second-level manager",
            "second-level manager answers to first-level manager",
            [ToolRequest(name="bwip_tool", args={"a": 4, "b": 5})],
            "bwip agent answers to first-level manager",
            "first-level manager answers to user",
        ],
    ):
        status = conv.execute()
        assert isinstance(status, UserMessageRequestStatus)
        assert conv.get_last_message().content == "first-level manager answers to user"


@pytest.mark.skip(
    reason="The shared vLLM model exhausts the output budget during chained delegation"
)
@retry_test(max_attempts=5)
def test_linear_chain_managerworkers_with_llms(vllm_responses_llm):
    """
    Failure rate:          2 out of 20
    Observed on:           2026-01-28
    Average success time:  15.58 seconds per successful attempt
    Average failure time:  7.67 seconds per failed attempt
    Max attempt:           5
    Justification:         (0.14 ** 5) ~= 4.7 / 100'000
    """
    llm = vllm_responses_llm

    fooza_agent = _get_fooza_agent(llm)
    bwip_agent = _get_bwip_agent(llm)
    zbuk_agent = _get_zbuk_agent(llm)

    # Linear chain: each level delegates to the next in a strict hierarchy
    third_level_group = ManagerWorkers(
        group_manager=Agent(
            llm=llm,
            custom_instruction="You are a third-level manager. Use your worker fooza for related work.",
        ),
        workers=[fooza_agent],
        name="third_level_group",
        description="Third level group",
    )
    second_level_group = ManagerWorkers(
        group_manager=Agent(
            llm=llm,
            custom_instruction="You are a second-level manager. Use your workers for fooza and zbuk related computations.",
        ),
        workers=[third_level_group, zbuk_agent],
        name="second_level_group",
        description="Second level group",
    )
    first_level_group = ManagerWorkers(
        group_manager=Agent(
            llm=llm,
            custom_instruction="You are a first-level manager. Use your workers for fooza, bwip, zbuk related computations.",
        ),
        workers=[second_level_group, bwip_agent],
        name="first_level_group",
        description="First level group",
    )

    conv = first_level_group.start_conversation(
        messages="Compute the result of fooza(4, 2) and add it with bwip(4,5) and zbuk(5,6)"
    )
    ###
    ###
    ###          manager
    ###             |
    ### second_level_group
    ###        |          |
    ### third_level_group  worker_2
    ###        |
    ###    worker_1
    ###
    status = conv.execute()
    assert isinstance(status, UserMessageRequestStatus)
    ans = fooza_tool.func(4, 2) + bwip_tool.func(4, 5) + zbuk_tool.func(5, 6)
    assert str(ans) in conv.get_last_message().content


def test_multi_managers_with_mock_outputs(vllm_responses_llm):
    llm = vllm_responses_llm

    fooza_agent = _get_fooza_agent(llm)
    bwip_agent = _get_bwip_agent(llm)
    zbuk_agent = _get_zbuk_agent(llm)

    # Two second-level managers, each with their own workers
    second_level_group_1 = ManagerWorkers(
        group_manager=Agent(
            llm=llm,
            custom_instruction="You are second level group 1 manager. Use your worker fooza for related work.",
        ),
        workers=[fooza_agent],
        name="second_level_group_1",
        description="Second level group 1",
    )
    second_level_group_2 = ManagerWorkers(
        group_manager=Agent(
            llm=llm,
            custom_instruction="You are second level group 2 manager. Use your workers bwip and zbuk for related work.",
        ),
        workers=[bwip_agent, zbuk_agent],
        name="second_level_group_2",
        description="Second level group 2",
    )
    first_level_group = ManagerWorkers(
        group_manager=Agent(
            llm=llm,
            custom_instruction="You are first level group manager. Use your workers second level group 1 and group 2 managers for related work.",
        ),
        workers=[second_level_group_1, second_level_group_2],
        name="first_level_group",
        description="First level group",
    )

    conv = first_level_group.start_conversation(
        messages="Compute the result of fooza(4, 2), bwip(4,5), and zbuk(5,6)"
    )
    ###
    ###
    ###                manager
    ###                |        |
    ### second_level_group_1  second_level_group_2
    ###         |                  |        |
    ###     worker_1             worker_2  worker_3
    ###
    with patch_llm(
        llm,
        outputs=[
            [
                ToolRequest(
                    name="send_message",
                    args={"recipient": "second_level_group_1", "message": "calculate fooza(4,2)"},
                ),
                ToolRequest(
                    name="send_message",
                    args={
                        "recipient": "second_level_group_2",
                        "message": "calculate bwip(4,5) and zbuk(5,6)",
                    },
                ),
            ],  # multiple tool requests of first-level manager
            [
                ToolRequest(
                    name="send_message",
                    args={"recipient": "fooza_agent", "message": "calculate fooza(4,2)"},
                )
            ],  # tool request of second-level manager 1
            [ToolRequest(name="fooza_tool", args={"a": 4, "b": 2})],
            "fooza agent answers to second-level manager 1",
            "second-level manager 1 answers to first-level manager",
            [
                ToolRequest(
                    name="send_message",
                    args={"recipient": "bwip_agent", "message": "calculate bwip(4,5)"},
                ),
                ToolRequest(
                    name="send_message",
                    args={"recipient": "zbuk_agent", "message": "calculate zbuk(5,6)"},
                ),
            ],  # tool requests of second-level manager 2
            [ToolRequest(name="bwip_tool", args={"a": 4, "b": 5})],
            "bwip agent answers to second-level manager 2",
            [ToolRequest(name="zbuk_tool", args={"a": 5, "b": 6})],
            "zbuk agent answers to second-level manager 2",
            "second-level manager 2 answers to first-level manager",
            "first-level manager answers to user",
        ],
    ):
        status = conv.execute()
        assert isinstance(status, UserMessageRequestStatus)
        assert conv.get_last_message().content == "first-level manager answers to user"


@retry_test(max_attempts=16)
def test_multi_managers_with_llms(vllm_responses_llm):
    """
    Failure rate:          5 out of 10
    Observed on:           2026-06-01
    Average success time:  No time measurement
    Average failure time:  No time measurement
    Max attempt:           16
    Justification:         (0.50 ** 16) ~= 1.5 / 100'000
    """
    llm = vllm_responses_llm

    fooza_agent = _get_fooza_agent(llm)
    bwip_agent = _get_bwip_agent(llm)
    zbuk_agent = _get_zbuk_agent(llm)

    # Two second-level managers, each with their own workers
    second_level_group_1 = ManagerWorkers(
        group_manager=Agent(
            llm=llm,
            custom_instruction=(
                "You are second level group 1 manager. Use your worker fooza for related "
                "work. When asked for fooza, delegate to fooza_agent and return the numeric "
                "fooza result to your caller. Treat send_message tool results as worker "
                "replies; do not say you are waiting after receiving a tool result."
            ),
        ),
        workers=[fooza_agent],
        name="second_level_group_1",
        description="Second level group 1",
    )
    second_level_group_2 = ManagerWorkers(
        group_manager=Agent(
            llm=llm,
            custom_instruction=(
                "You are second level group 2 manager. Use your workers bwip and zbuk for "
                "related work. When asked for both bwip and zbuk, delegate to both workers, "
                "treat send_message tool results as worker replies, and return both numeric "
                "results to your caller. Do not say you are waiting after receiving tool results."
            ),
        ),
        workers=[bwip_agent, zbuk_agent],
        name="second_level_group_2",
        description="Second level group 2",
    )
    first_level_group = ManagerWorkers(
        group_manager=Agent(
            llm=llm,
            custom_instruction=(
                "You are first level group manager. Use second_level_group_1 for fooza and "
                "second_level_group_2 for bwip and zbuk. You must collect both group replies, "
                "add the fooza, bwip, and zbuk numeric results, and answer with the final sum. "
                "Treat send_message tool results as group replies. Do not say you are waiting "
                "after receiving tool results. Do not answer with a partial result."
            ),
        ),
        workers=[second_level_group_1, second_level_group_2],
        name="first_level_group",
        description="First level group",
    )

    conv = first_level_group.start_conversation(
        messages=(
            "Compute fooza(4, 2), bwip(4, 5), and zbuk(5, 6), then add all three "
            "results. Return the final numeric sum."
        )
    )
    ###
    ###
    ###                manager
    ###                |        |
    ### second_level_group_1  second_level_group_2
    ###         |                  |        |
    ###     worker_1             worker_2  worker_3
    ###
    status = conv.execute()
    assert isinstance(status, UserMessageRequestStatus)
    ans = fooza_tool.func(4, 2) + bwip_tool.func(4, 5) + zbuk_tool.func(5, 6)
    assert str(ans) in conv.get_last_message().content
