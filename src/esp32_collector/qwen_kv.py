"""Incremental Qwen3-VL prefill with a bounded per-stream visual KV cache."""

from pathlib import Path

from .qwen_window import load_checkpoint


class QwenVisualCache:
    def __init__(self, model, processor, device, *, system_prompt, token_budget, max_new_tokens):
        import torch
        from transformers import DynamicCache

        self.torch = torch
        self.new_cache = DynamicCache
        self.model = model
        self.processor = processor
        self.tokenizer = processor.tokenizer
        self.device = device
        self.token_budget = token_budget
        self.max_new_tokens = max_new_tokens
        self.context_limit = model.config.get_text_config().max_position_embeddings
        eos = model.generation_config.eos_token_id
        self.eos_ids = set(eos if isinstance(eos, (tuple, list)) else (eos,))
        self.yes_ids = self._single_token_ids(("Yes", "yes", " YES", " yes"))
        self.no_ids = self._single_token_ids(("No", "no", " NO", " no"))
        if not self.yes_ids or not self.no_ids:
            raise ValueError("Tokenizer needs at least one single-token yes and no variant")
        self.system_ids = self.text_ids([{"role": "system", "content": system_prompt}])
        if self.system_ids.shape[1] >= token_budget or token_budget + max_new_tokens >= self.context_limit:
            raise ValueError("--kv-cache-tokens must fit the Qwen context and leave room for frames and generation")
        self.reset()

    @property
    def tokens(self) -> int:
        return int(self.cache.get_seq_length())

    def start_segment(self):
        self.cache = self.new_cache()
        self.next_position = 0

    def reset(self):
        self.start_segment()
        self.frames_prefilled = 0
        self.rollovers = 0

    def text_ids(self, messages, *, generate=False):
        prompt = self.processor.apply_chat_template(messages, tokenize=False, add_generation_prompt=generate)
        return self.tokenizer(prompt, add_special_tokens=False, return_tensors="pt").input_ids.to(self.device)

    def _single_token_ids(self, words):
        ids = []
        for word in words:
            token = self.tokenizer.encode(word, add_special_tokens=False)
            if len(token) == 1 and int(token[0]) not in ids:
                ids.append(int(token[0]))
        return ids

    def forward(self, input_ids, *, logits=False, vision=None):
        """Append one causal chunk using physical text positions and native 3D mRoPE."""
        length = input_ids.shape[1]
        start = self.tokens
        text_positions = self.torch.arange(start, start + length, device=self.device).view(1, 1, -1)
        inputs = {}
        if vision is None:
            positions = text_positions.expand(3, -1, -1) + self.next_position - start
            next_position = self.next_position + length
        else:
            kind, pixels, grid, token_types = vision
            if token_types is None:
                token_id = self.model.config.image_token_id if kind == "image" else self.model.config.video_token_id
                token_types = input_ids.eq(token_id).int()
                if kind == "video":
                    token_types = token_types * 2
            grid_kwarg = "image_grid_thw" if kind == "image" else "video_grid_thw"
            positions, delta = self.model.model.get_rope_index(input_ids, token_types, **{grid_kwarg: grid})
            positions = positions + self.next_position
            next_position = self.next_position + length + int(delta.item())
            if kind == "image":
                inputs = {"pixel_values": pixels, "image_grid_thw": grid}
            else:
                inputs = {"pixel_values_videos": pixels, "video_grid_thw": grid}
        position_ids = self.torch.cat((text_positions, positions), dim=0)

        # A visual prefill uses the native DeepStack features and skips the LM head.
        predict = self.model if logits else self.model.model
        if logits:
            inputs["logits_to_keep"] = 1
        result = predict(input_ids=input_ids, position_ids=position_ids, past_key_values=self.cache,
                         use_cache=True, return_dict=True, **inputs)
        self.cache = result.past_key_values
        self.next_position = next_position
        return result.logits if logits else None

    def append_frame(self, image, timestamp_s: float) -> bool:
        """Encode and prefill one new image. Return whether a new segment was needed."""
        content = [
            {"type": "image", "image": image},
            {"type": "text", "text": f"Source video time: {timestamp_s:.3f}s."},
        ]
        prompt = self.processor.apply_chat_template(
            [{"role": "user", "content": content}], tokenize=False, add_generation_prompt=False,
        )
        inputs = self.processor(text=[prompt], images=[image], return_tensors="pt").to(self.device)
        frame_tokens = inputs.input_ids.shape[1]
        if self.system_ids.shape[1] + frame_tokens > self.token_budget:
            raise ValueError("A frame exceeds the KV cache budget. Reduce its size or increase --kv-cache-tokens")

        with self.torch.inference_mode():
            rolled_over = self.tokens + frame_tokens > self.token_budget
            if rolled_over:
                self.start_segment()
                self.rollovers += 1
            if not self.tokens:
                self.forward(self.system_ids)
            self.forward(inputs.input_ids, vision=(
                "image", inputs.pixel_values, inputs.image_grid_thw,
                getattr(inputs, "mm_token_type_ids", None),
            ))
        self.frames_prefilled += 1
        return rolled_over

    def append_video_clip(self, images, timestamps_s) -> bool:
        """Encode and prefill a native video clip. Return whether a new segment was needed."""
        if not images or not timestamps_s or len(images) != len(timestamps_s):
            raise ValueError("A video clip needs matching, non-empty images and timestamps")
        if len(images) == 1:
            return self.append_frame(images[0], timestamps_s[0])
        content = [
            {"type": "video"},
            {"type": "text", "text": f"Source video clip: {timestamps_s[0]:.3f}s to {timestamps_s[-1]:.3f}s."},
        ]
        prompt = self.processor.apply_chat_template(
            [{"role": "user", "content": content}], tokenize=False, add_generation_prompt=False,
        )
        span = max(float(timestamps_s[-1]) - float(timestamps_s[0]), 1e-3)
        clip_fps = (len(images) - 1) / span
        video_metadata = [{
            "fps": clip_fps,
            "total_num_frames": len(images),
            "frames_indices": list(range(len(images))),
            "duration": span,
        }]
        inputs = self.processor(
            text=[prompt], videos=[list(images)], video_metadata=video_metadata,
            do_sample_frames=False, return_tensors="pt",
        ).to(self.device)
        clip_tokens = inputs.input_ids.shape[1]
        if self.system_ids.shape[1] + clip_tokens > self.token_budget:
            raise ValueError("A video clip exceeds the KV cache budget. Reduce it or increase --kv-cache-tokens")

        with self.torch.inference_mode():
            rolled_over = self.tokens + clip_tokens > self.token_budget
            if rolled_over:
                self.start_segment()
                self.rollovers += 1
            if not self.tokens:
                self.forward(self.system_ids)
            self.forward(inputs.input_ids, vision=(
                "video", inputs.pixel_values_videos, inputs.video_grid_thw,
                getattr(inputs, "mm_token_type_ids", None),
            ))
        self.frames_prefilled += len(images)
        return rolled_over

    def probe_yes_no(self, context: str, *, prompt: str) -> float:
        """Score a yes/no question from one forward pass over the final position."""
        message = f"{prompt}\nContext:\n{context}"
        ids = self.text_ids([{"role": "user", "content": message}], generate=True)
        prefix_tokens, prefix_pos = self.tokens, self.next_position
        if prefix_tokens + ids.shape[1] + 1 > self.context_limit:
            raise ValueError("Qwen's yes/no probe exceeds its context length")
        with self.torch.inference_mode():
            try:
                logits = self.forward(ids, logits=True)
                last = logits[0, -1].float()
                yes_log = self.torch.logsumexp(last[self.yes_ids], dim=0)
                no_log = self.torch.logsumexp(last[self.no_ids], dim=0)
                return float(self.torch.sigmoid(yes_log - no_log).item())
            finally:
                self.cache.crop(prefix_tokens)
                self.next_position = prefix_pos

    def _decode(self, ids, *, limit: int, error: str) -> str:
        prefix_tokens, prefix_pos = self.tokens, self.next_position
        if prefix_tokens + ids.shape[1] + limit > self.context_limit:
            raise ValueError(error)
        generated = []
        # The stream executor is the sole cache writer. Reuse its prefix in place
        # and roll back the temporary query and output before ingest resumes.
        with self.torch.inference_mode():
            try:
                logits = self.forward(ids, logits=True)
                for step in range(limit):
                    token = logits[:, -1:].argmax(dim=-1)
                    token_id = int(token.item())
                    if token_id in self.eos_ids:
                        break
                    generated.append(token_id)
                    if step + 1 < limit:
                        logits = self.forward(token, logits=True)
            finally:
                self.cache.crop(prefix_tokens)
                self.next_position = prefix_pos
        return self.tokenizer.decode(generated, skip_special_tokens=True).strip()

    def plan(self, context: str) -> str:
        prompt = f"Check the stream now and return the plan. Context:\n{context}"
        ids = self.text_ids([{"role": "user", "content": prompt}], generate=True)
        return self._decode(ids, limit=self.max_new_tokens, error="Qwen's planning prompt exceeds its context length")

    def generate_reply(
        self, context: str, *, prompt: str, max_new_tokens: int | None = None,
        assistant_prefix: str = "",
    ) -> str:
        """Generate a reply on demand without retaining the query in the visual cache."""
        message = f"{prompt}\nContext:\n{context}"
        ids = self.text_ids([{"role": "user", "content": message}], generate=True)
        if assistant_prefix:
            prefix_ids = self.tokenizer(assistant_prefix, add_special_tokens=False,
                                        return_tensors="pt").input_ids.to(self.device)
            ids = self.torch.cat((ids, prefix_ids), dim=1)
        limit = self.max_new_tokens if max_new_tokens is None else max_new_tokens
        text = self._decode(ids, limit=limit, error="Qwen's reply prompt exceeds its context length")
        return f"{assistant_prefix}{text}".strip() if assistant_prefix else text


def load_kv_model(model_path: Path, *, device: str, system_prompt: str, token_budget: int, max_new_tokens: int):
    model, processor, target = load_checkpoint(model_path, device=device, model_types={"qwen3_vl"})
    return QwenVisualCache(model, processor, target, system_prompt=system_prompt, token_budget=token_budget,
                           max_new_tokens=max_new_tokens)
