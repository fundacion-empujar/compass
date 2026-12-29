"""
Unit tests for the early exit of the TransitionDecisionTool: an experience of the current work type without
a title keeps the conversation on that work type only in the turn it was added. Later turns are decided by
the transition LLM, so a title that was never collected cannot hold the conversation forever (CORE-961).

All LLM calls are mocked, no Gemini client is ever constructed.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent.agent_types import AgentInput, AgentOutput, AgentType
from app.agent.collect_experiences_agent._conversation_llm import ConversationLLMAgentOutput
from app.agent.collect_experiences_agent._dataextraction_llm import DataExtractionLLMResult
from app.agent.collect_experiences_agent._transition_decision_tool import TransitionDecision, \
    TransitionDecisionTool, TransitionReasoning, _find_incomplete_required_for_work_type
from app.agent.collect_experiences_agent._types import CollectedData
from app.agent.collect_experiences_agent.collect_experiences_agent import CollectExperiencesAgent, \
    CollectExperiencesAgentState
from app.agent.experience.work_type import WorkType
from app.context_vars import user_language_ctx_var
from app.conversation_memory.conversation_memory_types import ConversationContext, ConversationHistory, \
    ConversationTurn
from app.i18n.types import Locale

_WAGED = WorkType.FORMAL_SECTOR_WAGED_EMPLOYMENT


@pytest.fixture(autouse=True)
def _set_locale():
    token = user_language_ctx_var.set(Locale.ES_AR)
    yield
    user_language_ctx_var.reset(token)


def _experience(*, index: int, title: str | None, defined_at_turn_number: int | None,
                work_type: WorkType = _WAGED, company: str | None = "", start_date: str | None = "",
                end_date: str | None = "") -> CollectedData:
    return CollectedData(
        index=index,
        defined_at_turn_number=defined_at_turn_number,
        experience_title=title,
        company=company,
        start_date=start_date,
        end_date=end_date,
        paid_work=True,
        work_type=work_type.name
    )


def _context(turns: list[tuple[str, str]]) -> ConversationContext:
    """A conversation history with the given (user message, agent message) turns."""
    history = ConversationHistory(turns=[ConversationTurn(
        index=i,
        input=AgentInput(message=user_message),
        output=AgentOutput(
            message_for_user=agent_message,
            finished=False,
            agent_type=AgentType.COLLECT_EXPERIENCES_AGENT,
            agent_response_time_in_sec=0,
            llm_stats=[]
        )
    ) for i, (user_message, agent_message) in enumerate(turns)])
    return ConversationContext(all_history=history, history=history)


# The CORE-961 conversation, shaped after the ticket's account of the conversation (shortened).
# Job details are invented. A job saved without a title is the suspected state; the session's saved data was not available.
_CORE_961_TURNS = [
    ("", "¿Alguna vez trabajaste para una empresa o para otra persona a cambio de dinero?"),
    ("Sí", "¡Genial! Contame sobre ese trabajo."),
    ("Trabajé unas semanas en un mercado", "¿Cuál era tu puesto?"),
    ("Repartidor, de marzo a junio de 2024", "Perfecto. ¿Tuviste algún otro trabajo pago?"),
    ("Sí, ayudante de cocina en un restaurante de septiembre de 2024 a febrero de 2025",
     "Registré tu experiencia como Ayudante de cocina. ¿Tenés alguna otra experiencia laboral paga?"),
    ("No, eso es todo", "¡Entendido! Gracias por compartir todas tus experiencias laborales conmigo."),
    ("Continuemos", "¡Claro! Ya tenemos todas tus experiencias laborales de este tipo registradas."),
]


def _core_961_collected_data() -> list[CollectedData]:
    """One job was recorded without a title in an early turn, next to the two titled experiences."""
    return [
        _experience(index=0, title=None, defined_at_turn_number=2, company="Mercado", start_date=None,
                    end_date=None),
        _experience(index=1, title="Repartidor", defined_at_turn_number=3, company="", start_date="2024/03",
                    end_date="2024/06"),
        _experience(index=2, title="Ayudante de cocina", defined_at_turn_number=4, company="Restaurante",
                    start_date="2024/09", end_date="2025/02"),
    ]


class TestFindIncompleteRequiredForWorkType:
    def test_untitled_experience_added_in_this_turn_is_reported(self):
        # GIVEN an experience of the current work type without a title, added in the current turn
        given_experience = _experience(index=0, title=None, defined_at_turn_number=5)

        # WHEN looking for experiences with missing required fields in turn 5
        actual = _find_incomplete_required_for_work_type([given_experience], _WAGED, current_turn_index=5)

        # THEN the experience is reported, missing its title
        assert actual == [(0, given_experience, ["experience_title"])]

    @pytest.mark.parametrize("given_title", [None, "", "   "])
    def test_untitled_experience_added_in_an_earlier_turn_is_not_reported(self, given_title):
        # GIVEN an experience of the current work type without a title, added in an earlier turn
        given_experience = _experience(index=0, title=given_title, defined_at_turn_number=2)

        # WHEN looking for experiences with missing required fields in turn 5
        actual = _find_incomplete_required_for_work_type([given_experience], _WAGED, current_turn_index=5)

        # THEN it is not reported, so it cannot block the transition
        assert actual == []

    @pytest.mark.parametrize("given_defined_at_turn_number", [None, -1])
    def test_untitled_experience_with_unknown_turn_is_not_reported(self, given_defined_at_turn_number):
        # GIVEN an untitled experience whose turn is unknown (e.g. a conversation stored before the turn was tracked)
        given_experience = _experience(index=0, title=None, defined_at_turn_number=given_defined_at_turn_number)

        # WHEN looking for experiences with missing required fields
        actual = _find_incomplete_required_for_work_type([given_experience], _WAGED, current_turn_index=5)

        # THEN it is not reported
        assert actual == []

    def test_untitled_experience_of_another_work_type_is_not_reported(self):
        # GIVEN an untitled experience added in this turn, but of another work type
        given_experience = _experience(index=0, title=None, defined_at_turn_number=5,
                                       work_type=WorkType.SELF_EMPLOYMENT)

        # WHEN looking for experiences of the current work type with missing required fields
        actual = _find_incomplete_required_for_work_type([given_experience], _WAGED, current_turn_index=5)

        # THEN it is not reported
        assert actual == []

    def test_titled_experience_added_in_this_turn_is_not_reported(self):
        # GIVEN an experience with a title, added in this turn
        given_experience = _experience(index=0, title="Repartidor", defined_at_turn_number=5)

        # WHEN looking for experiences with missing required fields
        actual = _find_incomplete_required_for_work_type([given_experience], _WAGED, current_turn_index=5)

        # THEN it is not reported
        assert actual == []

    def test_no_exploring_type(self):
        # GIVEN every work type has been explored
        given_experience = _experience(index=0, title=None, defined_at_turn_number=5)

        # WHEN looking for experiences with missing required fields without a current work type
        actual = _find_incomplete_required_for_work_type([given_experience], None, current_turn_index=5)

        # THEN nothing is reported
        assert actual == []


async def _decide(*, collected_data: list[CollectedData], context: ConversationContext, user_message: str,
                  llm_decision: TransitionDecision) -> tuple[TransitionDecision, AsyncMock]:
    """Run the TransitionDecisionTool with the LLM call mocked to return the given decision."""
    tool = TransitionDecisionTool(MagicMock())
    mock_internal_execute = AsyncMock(return_value=(
        llm_decision, TransitionReasoning(reasoning="test", confidence="high"), [], 0, None))
    with patch.object(TransitionDecisionTool, "_get_llm", return_value=MagicMock()), \
            patch.object(tool, "_internal_execute", mock_internal_execute):
        actual_decision, _, _ = await tool.execute(
            collected_data=collected_data,
            exploring_type=_WAGED,
            unexplored_types=list(CollectExperiencesAgentState(session_id=1).unexplored_types),
            explored_types=[],
            conversation_context=context,
            user_input=AgentInput(message=user_message)
        )
    return actual_decision, mock_internal_execute


class TestTransitionDecisionToolEarlyExit:
    @pytest.mark.asyncio
    async def test_untitled_experience_added_in_this_turn_continues_without_asking_the_llm(self):
        # GIVEN the user has just mentioned a job without its title, in the current turn
        given_context = _context(_CORE_961_TURNS[:2])
        given_collected_data = [_experience(index=0, title=None, defined_at_turn_number=len(given_context.all_history.turns),
                                            company="Mercado", start_date=None, end_date=None)]

        # WHEN deciding the transition (and the LLM would end the work type)
        actual_decision, mock_llm = await _decide(collected_data=given_collected_data, context=given_context,
                                                  user_message="Trabajé unas semanas en un mercado",
                                                  llm_decision=TransitionDecision.END_WORKTYPE)

        # THEN the conversation stays on the current work type, so the user can still name the job
        assert actual_decision == TransitionDecision.CONTINUE
        # AND the LLM was not asked
        mock_llm.assert_not_called()

    @pytest.mark.asyncio
    async def test_core_961_user_has_no_more_experiences(self):
        # GIVEN the CORE-961 conversation, where one job was recorded without a title in an early turn
        given_context = _context(_CORE_961_TURNS[:5])

        # WHEN the user says they have no more experiences of this type, and the LLM decides to end the work type
        actual_decision, mock_llm = await _decide(collected_data=_core_961_collected_data(), context=given_context,
                                                  user_message="No, eso es todo",
                                                  llm_decision=TransitionDecision.END_WORKTYPE)

        # THEN the LLM's decision is used, so the conversation moves to the next work type
        mock_llm.assert_called_once()
        assert actual_decision == TransitionDecision.END_WORKTYPE

    @pytest.mark.asyncio
    async def test_core_961_already_stuck_user_asks_to_continue(self):
        # GIVEN a user already stuck in the CORE-961 conversation
        given_context = _context(_CORE_961_TURNS[:6])

        # WHEN the user asks to continue, and the LLM decides to end the work type
        actual_decision, mock_llm = await _decide(collected_data=_core_961_collected_data(), context=given_context,
                                                  user_message="Continuemos",
                                                  llm_decision=TransitionDecision.END_WORKTYPE)

        # THEN the LLM's decision is used
        mock_llm.assert_called_once()
        assert actual_decision == TransitionDecision.END_WORKTYPE


class TestCollectExperiencesAgentLeavesTheStuckWorkType:
    @pytest.mark.asyncio
    async def test_core_961_continue_moves_to_the_next_work_type(self):
        # GIVEN a user stuck on the first work type, with an untitled experience recorded in an early turn
        given_state = CollectExperiencesAgentState(session_id=1, collected_data=_core_961_collected_data(),
                                                   first_time_visit=False)
        given_context = _context(_CORE_961_TURNS[:6])
        agent = CollectExperiencesAgent()
        agent.set_state(given_state)

        conversation_output = ConversationLLMAgentOutput(message_for_user="...", finished=False,
                                                         agent_type=AgentType.COLLECT_EXPERIENCES_AGENT,
                                                         agent_response_time_in_sec=0, llm_stats=[])

        # WHEN the user writes "Continuemos" and the transition LLM decides that the work type is done
        with patch("app.agent.collect_experiences_agent.collect_experiences_agent._DataExtractionLLM") as mock_extraction, \
                patch("app.agent.collect_experiences_agent.collect_experiences_agent._ConversationLLM") as mock_conversation, \
                patch.object(TransitionDecisionTool, "_get_llm", return_value=MagicMock()), \
                patch.object(TransitionDecisionTool, "_internal_execute", AsyncMock(return_value=(
                    TransitionDecision.END_WORKTYPE, TransitionReasoning(reasoning="test", confidence="high"), [], 0,
                    None))):
            mock_extraction.return_value.execute = AsyncMock(return_value=DataExtractionLLMResult(
                last_referenced_experience_index=-1, llm_stats=[], has_user_updates=False))
            mock_conversation.return_value.execute = AsyncMock(return_value=conversation_output)

            await agent.execute(AgentInput(message="Continuemos"), given_context)

        # THEN the first work type is explored and the conversation moves to the next one, without starting over
        assert given_state.explored_types == [_WAGED]
        assert given_state.unexplored_types[0] == WorkType.SELF_EMPLOYMENT
        assert len(given_state.collected_data) == 3
        # AND the reply asks about the next work type
        actual_last_call = mock_conversation.return_value.execute.call_args_list[-1].kwargs
        assert actual_last_call["exploring_type"] == WorkType.SELF_EMPLOYMENT
        assert actual_last_call["first_time_visit"] is False
