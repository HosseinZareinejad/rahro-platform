"""Re-export of the in-process stack for the tests."""

from support_api.agent.localstack import *  # noqa: F403
from support_api.agent.localstack import GatewayStub, agent_stack  # noqa: F401
