from __future__ import annotations

import unittest

from nexuscode.agent import AgentRuntime as LegacyAgentRuntime
from nexuscode.errors import NexusCodeError
from nexuscode.providers.openai_compatible import (
    OpenAICompatibleProvider as LegacyOpenAICompatibleProvider,
)
from nexuscode.terminal import ManagedTerminalManager as LegacyManagedTerminalManager

import efficientagent
import nexuscode
from efficientagent.agent import AgentRuntime
from efficientagent.errors import EfficientAgentError
from efficientagent.providers.openai_compatible import OpenAICompatibleProvider
from efficientagent.terminal import ManagedTerminalManager


class IdentityTests(unittest.TestCase):
    def test_canonical_package_and_legacy_import_alias(self):
        self.assertEqual(efficientagent.__version__, nexuscode.__version__)
        self.assertIs(AgentRuntime, LegacyAgentRuntime)
        self.assertIs(OpenAICompatibleProvider, LegacyOpenAICompatibleProvider)
        self.assertIs(EfficientAgentError, NexusCodeError)
        self.assertIs(ManagedTerminalManager, LegacyManagedTerminalManager)


if __name__ == "__main__":
    unittest.main()
