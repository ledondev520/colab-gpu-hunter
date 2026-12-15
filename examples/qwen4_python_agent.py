"""Run an Agents SDK turn against Qwen4 with local tools and persistent history."""

import os

from agents import (
    Agent,
    ModelRetrySettings,
    ModelSettings,
    OpenAIChatCompletionsModel,
    RunConfig,
    Runner,
    SQLiteSession,
    retry_policies,
)
from openai import AsyncOpenAI

BASE_URL = os.environ.get("QWEN4_BASE_URL", "http://127.0.0.1:8080/v1")
MODEL = os.environ.get("QWEN4_MODEL", "qwen4-35b-a3b-heretic")


def qwen4_agent(client, tools, *, instructions):
    return Agent(
        name="Qwen4",
        instructions=instructions,
        model=OpenAIChatCompletionsModel(
            model=MODEL,
            openai_client=client,
            strict_feature_validation=True,
        ),
        tools=list(tools),
        model_settings=ModelSettings(
            parallel_tool_calls=False,
            retry=ModelRetrySettings(
                max_retries=2,
                policy=retry_policies.any(
                    retry_policies.network_error(),
                    retry_policies.http_status({408, 429, 500, 502, 503, 504}),
                ),
            ),
        ),
    )


async def run_turn(prompt, *, tools, instructions, session_id, session_db):
    """Use one session ID per conversation and keep the database on the client."""
    session = SQLiteSession(session_id, session_db)
    try:
        async with AsyncOpenAI(
            api_key=os.environ["QWEN4_API_KEY"], base_url=BASE_URL, max_retries=0
        ) as client:
            agent = qwen4_agent(client, tools, instructions=instructions)
            return await Runner.run(
                agent, prompt, session=session, run_config=RunConfig(tracing_disabled=True)
            )
    finally:
        session.close()
