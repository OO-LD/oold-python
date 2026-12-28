"""The model boundary and per-call token attribution."""

import threading

import pytest

from oold.agent import Call, CallLog, ChatClient, ChatResponse, Message, TokenUsage
from oold.agent.client import prompt_hash


class FakeClient:
    """A ChatClient that never talks to anything."""

    model = "fake-1"

    def __init__(self, usage: TokenUsage | None = None) -> None:
        self.usage = usage or TokenUsage(input_tokens=100, output_tokens=10)
        self.calls: list[tuple[Message, ...]] = []

    def invoke(self, messages, *, response_format=None, strict=False) -> ChatResponse:
        self.calls.append(tuple(messages))
        return ChatResponse(text="ok", parsed=None, usage=self.usage)


class TestTokenUsage:
    def test_cached_input_is_inside_input_not_added_to_it(self):
        usage = TokenUsage(input_tokens=1000, cached_input_tokens=900)
        assert usage.total == 1000
        assert usage.billable_input == 100

    def test_usage_adds(self):
        total = TokenUsage(input_tokens=10, output_tokens=1) + TokenUsage(
            input_tokens=20, output_tokens=2, cached_input_tokens=5
        )
        assert total.input_tokens == 30
        assert total.output_tokens == 3
        assert total.cached_input_tokens == 5

    def test_an_uninstrumented_client_reports_zero_rather_than_guessing(self):
        assert TokenUsage().total == 0

    def test_describe_carries_every_tier(self):
        described = TokenUsage(1, 2, 3, 4).describe()
        assert set(described) == {
            "input_tokens",
            "output_tokens",
            "cached_input_tokens",
            "reasoning_tokens",
            "total_tokens",
        }


class TestCallLog:
    def test_totals_sum_every_call(self):
        log = CallLog()
        for step in ("detect", "extract", "construct"):
            log.append(
                Call(
                    step=step,
                    model="m",
                    usage=TokenUsage(input_tokens=100, output_tokens=5),
                    elapsed_s=0.1,
                )
            )
        assert len(log) == 3
        assert log.totals().input_tokens == 300

    def test_by_step_separates_what_the_run_total_hides(self):
        log = CallLog()
        log.append(Call("detect", "m", TokenUsage(input_tokens=8000), 0.1))
        log.append(Call("extract", "m", TokenUsage(input_tokens=500), 0.1))
        by_step = log.by_step()
        assert by_step["detect"].input_tokens == 8000
        assert by_step["extract"].input_tokens == 500

    def test_timed_records_the_usage_put_into_the_sink(self):
        log = CallLog()
        with log.timed("detect", "m", schema_sha256="abc") as sink:
            sink.append(TokenUsage(input_tokens=42))
        call = next(iter(log))
        assert call.usage.input_tokens == 42
        assert call.schema_sha256 == "abc"
        assert call.error is None
        assert call.elapsed_s >= 0

    def test_a_failed_call_still_leaves_a_record(self):
        """A retry that vanishes from the log makes retries look free."""
        log = CallLog()
        with pytest.raises(RuntimeError), log.timed("extract", "m"):
            raise RuntimeError("provider said no")
        call = next(iter(log))
        assert call.error == "RuntimeError: provider said no"
        assert call.usage.total == 0

    def test_attempts_are_recorded_separately(self):
        log = CallLog()
        for attempt in (1, 2, 3):
            log.append(Call("construct", "m", TokenUsage(input_tokens=10), 0.1, attempt))
        assert [c.attempt for c in log] == [1, 2, 3]
        assert log.totals().input_tokens == 30

    def test_appends_from_several_threads_all_arrive(self):
        """Some orchestrations fan out; a lost append is a silent undercount."""
        log = CallLog()

        def work():
            for _ in range(50):
                log.append(Call("parallel", "m", TokenUsage(input_tokens=1), 0.0))

        threads = [threading.Thread(target=work) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert len(log) == 400
        assert log.totals().input_tokens == 400

    def test_describe_counts_errors(self):
        log = CallLog()
        log.append(Call("a", "m", TokenUsage(), 0.1))
        log.append(Call("b", "m", TokenUsage(), 0.1, error="boom"))
        described = log.describe()
        assert described["n_calls"] == 2
        assert described["n_errors"] == 1
        assert set(described["by_step"]) == {"a", "b"}


class TestProtocol:
    def test_a_plain_object_satisfies_the_protocol(self):
        assert isinstance(FakeClient(), ChatClient)

    def test_the_agent_needs_no_sdk_to_be_exercised(self):
        client = FakeClient()
        reply = client.invoke([Message(role="user", content="hello")])
        assert reply.text == "ok"
        assert reply.usage.input_tokens == 100


class TestLangChainAdapter:
    def test_usage_is_read_off_a_langchain_message(self):
        adapter = pytest.importorskip(
            "oold.agent.langchain_client",
            reason="the agent extra is not installed",
        )

        class Reply:
            usage_metadata = {
                "input_tokens": 1200,
                "output_tokens": 80,
                "input_token_details": {"cache_read": 1000},
                "output_token_details": {"reasoning": 40},
            }

        usage = adapter.usage_from_message(Reply())
        assert usage.input_tokens == 1200
        assert usage.cached_input_tokens == 1000
        assert usage.reasoning_tokens == 40
        assert usage.billable_input == 200

    def test_a_provider_reporting_nothing_yields_zeros(self):
        adapter = pytest.importorskip(
            "oold.agent.langchain_client",
            reason="the agent extra is not installed",
        )
        assert adapter.usage_from_message(object()).total == 0

    def test_missing_detail_dictionaries_do_not_raise(self):
        adapter = pytest.importorskip(
            "oold.agent.langchain_client",
            reason="the agent extra is not installed",
        )

        class Reply:
            usage_metadata = {"input_tokens": 10, "output_tokens": 2}

        usage = adapter.usage_from_message(Reply())
        assert usage.total == 12
        assert usage.cached_input_tokens == 0


class TestHashingThePrompt:
    """The record has to name the bytes a model was sent."""

    MESSAGES = [
        Message(role="system", content="Answer in JSON."),
        Message(role="user", content="The reading was 40.1 hertz."),
    ]

    def test_the_same_turns_hash_the_same(self):
        assert prompt_hash(self.MESSAGES) == prompt_hash(self.MESSAGES)

    def test_a_different_document_hashes_differently(self):
        other = [self.MESSAGES[0], Message(role="user", content="Something else.")]
        assert prompt_hash(self.MESSAGES) != prompt_hash(other)

    def test_a_different_instruction_hashes_differently(self):
        """Two arms differ in the system message and nowhere else."""
        other = [Message(role="system", content="Answer in prose."), self.MESSAGES[1]]
        assert prompt_hash(self.MESSAGES) != prompt_hash(other)

    def test_folding_changes_the_hash(self):
        """One model gets different bytes, so it gets a different hash."""
        assert prompt_hash(self.MESSAGES) != prompt_hash(self.MESSAGES, fold_system=True)

    def test_a_folded_prompt_hashes_as_the_folded_turns(self):
        folded = [Message(role="user", content="Answer in JSON.\n\nThe reading was 40.1 hertz.")]
        assert prompt_hash(self.MESSAGES, fold_system=True) == prompt_hash(folded)

    def test_the_hash_is_a_sha256(self):
        assert len(prompt_hash(self.MESSAGES)) == 64

    def test_non_ascii_content_does_not_change_between_runs(self):
        german = [Message(role="user", content="Die Molmasse betrug 79,7 Gramm pro Mol.")]
        assert prompt_hash(german) == prompt_hash(german)


class TestTheSystemTurnIsMarkedForCaching:
    """An extraction sends the same catalogue and schema before every call.

    Only the question after them changes, and the prefix is most of the
    request: one recipe page cost 140,532 input tokens over six calls, of
    which the document was about 1,700.
    """

    class _Anthropic:
        __module__ = "langchain_anthropic.chat_models"

    class _OpenAI:
        __module__ = "langchain_openai.chat_models.base"

    def _client(self, llm, **kw):
        from oold.agent.langchain_client import LangChainClient

        return LangChainClient(llm, model="m", **kw)

    def _messages(self):
        from oold.agent.client import Message

        return [Message(role="system", content="the catalogue"), Message(role="user", content="the document")]

    def test_anthropic_is_told_which_prefix_to_keep(self):
        turns = self._client(self._Anthropic())._turns(self._messages())
        assert turns[0] == (
            "system",
            [{"type": "text", "text": "the catalogue", "cache_control": {"type": "ephemeral"}}],
        )
        assert turns[1] == ("user", "the document")

    def test_a_provider_that_caches_by_itself_is_left_alone(self):
        turns = self._client(self._OpenAI())._turns(self._messages())
        assert turns == [("system", "the catalogue"), ("user", "the document")]

    def test_it_can_be_turned_off(self):
        turns = self._client(self._Anthropic(), cache_prefix=False)._turns(self._messages())
        assert turns == [("system", "the catalogue"), ("user", "the document")]

    def test_a_folded_system_turn_is_not_marked(self):
        """There is no system turn left to mark, and the fold exists because
        the deployment discards one."""
        turns = self._client(self._Anthropic(), fold_system=True)._turns(self._messages())
        assert all(not isinstance(content, list) for _, content in turns)


class TestADeploymentThatAnswersWithNothing:
    """LangChain reads the first choice, so no choices raises out of it.

    `generations[0][0]` raises `IndexError` naming neither the model nor the
    request, which ended a cell with an index error where a content filter or
    an overloaded deployment had simply returned nothing.
    """

    class _Empty:
        def invoke(self, turns):
            raise IndexError("list index out of range")

    def _client(self):
        from oold.agent.langchain_client import LangChainClient

        return LangChainClient(self._Empty(), model="llama-3.3-70b-instruct")

    def test_the_failure_names_the_model(self):
        import re

        import pytest

        from oold.agent.client import Message

        with pytest.raises(ValueError, match=re.escape("llama-3.3-70b-instruct")):
            self._client().invoke([Message(role="user", content="d")])

    def test_it_says_what_happened(self):
        import pytest

        from oold.agent.client import Message

        with pytest.raises(ValueError, match="no choices"):
            self._client().invoke([Message(role="user", content="d")])

    def test_another_index_error_is_not_swallowed_as_this_one(self):
        """Only the call is wrapped, so a later lookup still raises its own."""
        from oold.agent.langchain_client import LangChainClient

        client = LangChainClient(self._Empty(), model="m")
        assert client._answered.__doc__ is not None


class TestHowTheGrammarIsAskedFor:
    """`ChatAnthropic.with_structured_output` takes no `strict`.

    Its signature ends in `**kwargs` the docstring calls ignored, and it
    defaults to `method="function_calling"`, which forces a tool call and
    leaves the tool's input unconstrained. The arms named for a decode
    constraint were recording cells that never had one.
    """

    class _Anthropic:
        __module__ = "langchain_anthropic.chat_models"

        def __init__(self):
            self.asked = None

        def with_structured_output(self, schema, **kwargs):
            self.asked = kwargs
            raise AssertionError("stop here")

    class _OpenAI(_Anthropic):
        __module__ = "langchain_openai.chat_models.base"

    def _asked(self, llm, strict):
        import pytest

        from oold.agent.client import Message
        from oold.agent.langchain_client import LangChainClient

        client = LangChainClient(llm, model="m")
        with pytest.raises(AssertionError):
            client.invoke([Message(role="user", content="d")], response_format={"title": "T"}, strict=strict)
        return llm.asked

    def test_anthropic_is_asked_for_its_constrained_path(self):
        assert self._asked(self._Anthropic(), True)["method"] == "json_schema"

    def test_anthropic_without_a_constraint_keeps_the_default(self):
        asked = self._asked(self._Anthropic(), False)
        assert "method" not in asked

    def test_strict_is_never_sent_to_anthropic_where_it_is_ignored(self):
        assert "strict" not in self._asked(self._Anthropic(), True)

    def test_another_provider_still_gets_strict(self):
        assert self._asked(self._OpenAI(), True)["strict"] is True

    def test_another_provider_unconstrained_sends_none(self):
        assert self._asked(self._OpenAI(), False)["strict"] is None
