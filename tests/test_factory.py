from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from efficientagent.config import AgentConfig, AppConfig, ProviderConfig
from efficientagent.factory import RuntimeBundle, create_provider, create_runtime
from efficientagent.providers.openai_compatible import OpenAICompatibleProvider


class RuntimeFactoryTests(unittest.TestCase):
    def provider_config(self) -> ProviderConfig:
        return ProviderConfig(
            base_url="https://provider.example/v1",
            api_key_env="",
            model="fixture-model",
        )

    def test_create_provider_builds_openai_compatible_adapter(self):
        provider = create_provider(self.provider_config())
        self.assertIsInstance(provider, OpenAICompatibleProvider)
        self.assertEqual(
            provider.endpoint, "https://provider.example/v1/chat/completions"
        )
        with self.assertRaises(TypeError):
            create_provider("not-a-provider-config")

    def test_create_runtime_composes_and_closes_one_owned_bundle(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = AppConfig(
                provider=self.provider_config(),
                agent=AgentConfig(max_model_calls=3, max_total_calls=9),
            )
            bundle = create_runtime(root, config)
            self.assertIsInstance(bundle, RuntimeBundle)
            self.assertIs(bundle.agent, bundle.api.agent)
            self.assertIs(bundle.tools, bundle.agent.tools)
            self.assertEqual(bundle.agent.project_root, root.resolve())
            self.assertTrue((root / ".efficientagent" / "sessions.sqlite3").is_file())
            if os.name == "posix":
                self.assertEqual(
                    (root / ".efficientagent").stat().st_mode & 0o077,
                    0,
                )
            bundle.close()


if __name__ == "__main__":
    unittest.main()
