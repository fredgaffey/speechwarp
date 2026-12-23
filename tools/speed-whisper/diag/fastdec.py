"""Minimal greedy Whisper decoder: same tokens as `model.generate(language="en", task="transcribe")` without
timestamps, but each decoder step is one fixed-shape function over preallocated buffers, so on CUDA the whole step is
captured once as a CUDA graph and replayed. transformers' generate() spends most of its time in Python per token
(logits processors, cache bookkeeping, stopping criteria); this keeps only what greedy transcription needs:

    forced prompt  <|startoftranscript|><|en|><|transcribe|><|notimestamps|>
    suppress_tokens on every step, begin_suppress_tokens on the first generated step
    argmax; a row that has written <|endoftext|> keeps writing it

    dec = FastDecoder(model, batch=32)          # builds buffers (and the CUDA graph on first call)
    ids = dec(features)                          # (batch, n) generated ids, eot-padded, no prompt

Cross-attention keys/values are computed once per batch from the encoder output. Self-attention attends to a fixed
448-slot cache with a position mask, so every step has the same shapes.
"""
import torch
import torch.nn.functional as F


class FastDecoder:
    def __init__(self, model, batch, graphs=None, check_every=8, compact=False):
        self.m = model
        cfg, gen = model.config, model.generation_config
        dec = model.model.decoder
        self.dec = dec
        self.L = cfg.decoder_layers
        self.H = cfg.decoder_attention_heads
        self.D = cfg.d_model // self.H
        self.T = cfg.max_target_positions
        self.B = batch
        p = next(model.parameters())
        self.dev, self.dt = p.device, p.dtype
        self.graphs = (self.dev.type == "cuda") if graphs is None else graphs
        self.check_every = check_every
        # compact (no graphs only): every check_every steps, drop rows that have finished once a quarter of the rows
        # are done, and attend only over the filled part of the self-attention cache (rounded up to 64 slots). The
        # decoder is bound by memory traffic (cross keys/values are read for every row every step), so rows that keep
        # writing <|endoftext|> until the batch's longest piece ends cost as much as live ones.
        self.compact = compact and not self.graphs
        self.tc = None
        self.eot = gen.eos_token_id
        lang = gen.lang_to_id["<|en|>"]
        self.prompt = [gen.decoder_start_token_id, lang, gen.task_to_id["transcribe"], gen.no_timestamps_token_id]
        V = cfg.vocab_size
        sup = torch.zeros(V, device=self.dev, dtype=torch.float32)
        sup[list(gen.suppress_tokens or [])] = float("-inf")
        beg = torch.zeros(V, device=self.dev, dtype=torch.float32)
        beg[list(gen.begin_suppress_tokens or [])] = float("-inf")
        self.sup, self.beg = sup, beg
        kw = dict(device=self.dev, dtype=self.dt)
        B, L, H, D, T = self.B, self.L, self.H, self.D, self.T
        self.k = torch.zeros(L, B, H, T, D, **kw)
        self.v = torch.zeros(L, B, H, T, D, **kw)
        self.ck = None   # (L, B, H, S, D), allocated on first batch (S = encoder frames)
        self.cv = None
        self.tok = torch.zeros(B, dtype=torch.long, device=self.dev)
        self.pos = torch.zeros(1, dtype=torch.long, device=self.dev)
        self.done = torch.zeros(B, dtype=torch.bool, device=self.dev)
        self.out = torch.full((B, T), self.eot, dtype=torch.long, device=self.dev)
        self.ar = torch.arange(T, device=self.dev)
        self.rows = torch.arange(B, device=self.dev)
        self.full = (self.k, self.v, self.tok, self.done, self.rows)
        self.graph = None

    def _heads(self, x):  # (B, n, H*D) -> (B, H, n, D)
        return x.view(x.shape[0], x.shape[1], self.H, self.D).transpose(1, 2)

    @torch.no_grad()
    def _cross(self, enc):
        ks, vs = [], []
        for lyr in self.dec.layers:
            ks.append(self._heads(lyr.encoder_attn.k_proj(enc)))
            vs.append(self._heads(lyr.encoder_attn.v_proj(enc)))
        ck, cv = torch.stack(ks), torch.stack(vs)
        if self.compact:
            self.ck, self.cv = ck, cv
        elif self.ck is None or self.ck.shape != ck.shape:
            self.ck, self.cv = ck.clone(), cv.clone()
            self.graph = None
        else:
            self.ck.copy_(ck); self.cv.copy_(cv)

    @torch.no_grad()
    def _step(self):
        """One decoder step for every row at position self.pos; writes the next token into self.tok."""
        pos = self.pos
        x = self.dec.embed_tokens(self.tok[:, None]) + self.dec.embed_positions.weight[pos][None]   # (B, 1, C)
        tc = self.tc or self.T
        mask = (self.ar[:tc] <= pos)[None, None, None, :]                                           # (1,1,1,tc)
        for i, lyr in enumerate(self.dec.layers):
            a = lyr.self_attn
            h = lyr.self_attn_layer_norm(x)
            q = self._heads(a.q_proj(h))
            self.k[i].index_copy_(2, pos, self._heads(a.k_proj(h)))
            self.v[i].index_copy_(2, pos, self._heads(a.v_proj(h)))
            o = F.scaled_dot_product_attention(q, self.k[i, :, :, :tc], self.v[i, :, :, :tc], attn_mask=mask)
            x = x + a.out_proj(o.transpose(1, 2).reshape(x.shape))
            c = lyr.encoder_attn
            h = lyr.encoder_attn_layer_norm(x)
            o = F.scaled_dot_product_attention(self._heads(c.q_proj(h)), self.ck[i], self.cv[i])
            x = x + c.out_proj(o.transpose(1, 2).reshape(x.shape))
            h = lyr.final_layer_norm(x)
            x = x + lyr.fc2(lyr.activation_fn(lyr.fc1(h)))
        x = self.dec.layer_norm(x)
        logits = self.m.proj_out(x[:, 0]).float()
        first = pos == len(self.prompt) - 1          # (0 * -inf is nan, so select rather than multiply)
        logits = logits + self.sup + torch.where(first, self.beg, torch.zeros_like(self.beg))
        nxt = torch.where(self.done, torch.full_like(self.tok, self.eot), logits.argmax(-1))
        self.done |= nxt == self.eot
        self.tok.copy_(nxt)
        self.out.index_put_((self.rows, pos.expand_as(self.rows)), nxt)
        self.pos.add_(1)

    def _capture(self):
        s = torch.cuda.Stream()
        s.wait_stream(torch.cuda.current_stream())
        saved = [t.clone() for t in (self.k, self.v, self.tok, self.pos, self.done, self.out)]
        with torch.cuda.stream(s):
            for _ in range(3):
                self._step()
        torch.cuda.current_stream().wait_stream(s)
        for t, c in zip((self.k, self.v, self.tok, self.pos, self.done, self.out), saved):
            t.copy_(c)
        self.graph = torch.cuda.CUDAGraph()
        with torch.cuda.graph(self.graph):
            self._step()

    @torch.no_grad()
    def __call__(self, features, max_new_tokens=440):
        assert features.shape[0] == self.B, "pad the batch to the decoder's batch size"
        return self.decode_encoded(self.m.model.encoder(features).last_hidden_state, max_new_tokens)

    @torch.no_grad()
    def decode_encoded(self, enc, max_new_tokens=440, fixed_steps=None):
        """Decode from encoder output (B, S, C). fixed_steps: run exactly this many steps (timing), ignoring eot."""
        self._cross(enc)
        if self.graphs and self.graph is None:
            self._capture()
        self.k, self.v, self.tok, self.done, self.rows = self.full
        self.pos.zero_(); self.done.zero_(); self.out.fill_(self.eot)
        run = self.graph.replay if self.graphs else self._step
        P = len(self.prompt)
        steps = 0
        for t in range(P - 1 + max_new_tokens):
            if self.compact:
                self.tc = min(self.T, (t // 64 + 1) * 64)
            if t < P:
                self.tok.fill_(self.prompt[t])
                if t == P - 1:
                    self.done.zero_()   # prompt steps' own predictions are discarded
            run()
            steps += 1
            if fixed_steps is not None:
                if steps >= fixed_steps:
                    break
                continue
            if t >= P - 1 and (t - P + 1) % self.check_every == self.check_every - 1:
                live = ~self.done
                n = int(live.sum())
                if n == 0:
                    break
                if self.compact and n <= 0.75 * self.tok.shape[0]:
                    idx = live.nonzero().squeeze(1)
                    self.k, self.v = self.k[:, idx], self.v[:, idx]
                    self.ck, self.cv = self.ck[:, idx], self.cv[:, idx]
                    self.tok, self.done, self.rows = self.tok[idx], self.done[idx], self.rows[idx]
        n = steps - (P - 1)
        return self.out[:, P - 1:P - 1 + n].clone()
