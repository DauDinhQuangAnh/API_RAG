from __future__ import annotations

import os
from collections.abc import Generator
import backoff
from google import genai
from google.genai import types

from API_RAG_NEW.concurrency import acquire_llm_slot

from .base import LLM


GEMINI_PROVIDER = "gemini"


class OnlineLLMs(LLM):
    def __init__(self, name, api_key=None, model_version=None, fallback_models=None):
        self.name = name.lower()
        self.client = None
        self.model_version = model_version
        if fallback_models is not None:
            self.fallback_models = list(fallback_models)
        else:
            raw_fallbacks = os.getenv("GEMINI_FALLBACK_MODELS", "gemini-3.1-flash-lite")
            self.fallback_models = [
                m.strip()
                for m in raw_fallbacks.split(",")
                if m.strip() and m.strip() != model_version
            ]

        if self.name == GEMINI_PROVIDER:
            # Prefer explicit API key if provided; otherwise rely on GEMINI_API_KEY env var.
            if api_key:
                self.client = genai.Client(api_key=api_key)
            else:
                self.client = genai.Client()

    def _candidate_models(self):
        models = []
        for m in [self.model_version, *self.fallback_models]:
            if m and m not in models:
                models.append(m)
        return models

    def set_model(self, model):
        # Backwards-compat shim; accept an already-created client instance
        # (for example, if you want to share a single Client across objects).
        self.client = model

    def parse_message(self, messages):
        mapping = {
            "user": "user",
            "assistant": "model"
        }
        return [
            {"role": mapping[mess["role"]], "parts": mess["content"]}
            for mess in messages
        ]
    
    @backoff.on_exception(backoff.expo, Exception, max_tries=3)
    def create_agentic_chunker_message(self, system_prompt, messages, max_tokens=1000, temperature=1):
        if self.name != GEMINI_PROVIDER:
            raise ValueError(f"Unknown model name: {self.name}")
        if not self.client:
            raise ValueError("Gemini client is not initialized.")
        try:
            messages = self.parse_message(messages)
            with acquire_llm_slot():
                response = self.client.models.generate_content(
                    model=self.model_version,
                    contents=[
                        {"role": "user", "parts": system_prompt},
                        {
                            "role": "model",
                            "parts": "I understand. I will strictly follow your instruction!",
                        },
                        *messages,
                    ],
                    config=types.GenerateContentConfig(
                        max_output_tokens=max_tokens,
                        temperature=temperature,
                    ),
                )
            return response.text
        except Exception as e:
            print(f"Error occurred: {e}, retrying...")
            raise e   

    @backoff.on_exception(backoff.expo, Exception, max_tries=2)
    def generate_content(self, prompt):
        if not self.client:
            raise ValueError(
                "Client is not set. Please initialize Gemini client or call set_model()."
            )

        if self.name != GEMINI_PROVIDER:
            raise ValueError(f"Unknown model name: {self.name}")

        last_exc = None
        for model_name in self._candidate_models():
            try:
                with acquire_llm_slot():
                    response = self.client.models.generate_content(
                        model=model_name,
                        contents=prompt,
                    )
                content = response.text
                if not isinstance(content, str):
                    content = str(content)
                return content
            except Exception as exc:
                last_exc = exc
        raise last_exc

    def generate_content_stream(self, prompt: str) -> Generator[str, None, None]:
        """Sync generator: yield từng đoạn text khi LLM trả về."""
        if not self.client:
            raise ValueError(
                "Client is not set. Please initialize Gemini client or call set_model()."
            )
        if self.name != GEMINI_PROVIDER:
            raise ValueError(f"Unknown model name: {self.name}")

        last_exc = None
        for model_name in self._candidate_models():
            yielded = False
            try:
                with acquire_llm_slot():
                    for chunk in self.client.models.generate_content_stream(
                        model=model_name,
                        contents=prompt,
                    ):
                        text = getattr(chunk, "text", None)
                        if text:
                            yielded = True
                            yield text
                return
            except Exception as exc:
                last_exc = exc
                if yielded:
                    raise
        if last_exc is not None:
            raise last_exc
