"""How did fine-tuning change Whisper? Compares fine-tuned weights with openai/whisper-small.

    .venv/bin/python weight_diff.py runs/rb-zoom/best runs/ra-nozoom/best [--out results/weight-diff.json]

For each fine-tuned model: relative change ||dW|| / ||W|| by part (encoder conv front end, encoder layers,
decoder layers; attention vs feed-forward), and how low-rank each change is (share of the change's energy in its top
8 singular directions). Between two models: cosine similarity of their change vectors, overall and per layer
(do two runs move the weights the same way?).
"""
import argparse
import json
import re
from collections import defaultdict

import torch
from transformers import WhisperForConditionalGeneration


def load(path):
    return {k: v.float() for k, v in WhisperForConditionalGeneration.from_pretrained(path).state_dict().items()}


def group(name):
    if name.startswith("model.encoder.conv"):
        return "encoder front end (conv)"
    if "embed_positions" in name:
        return ("encoder" if "encoder" in name else "decoder") + " positions"
    if "embed_tokens" in name or name.startswith("proj_out"):
        return "token embeddings"
    m = re.match(r"model\.(encoder|decoder)\.layers\.(\d+)\.(\w+)", name)
    if m:
        part = m.group(3)
        kind = ("self-attention" if part.startswith("self_attn") else "cross-attention" if part.startswith("encoder_attn")
                else "feed-forward" if part.startswith("fc") else "layer norms")
        return f"{m.group(1)} {kind}"
    return "other"


def layer_of(name):
    m = re.match(r"model\.(encoder|decoder)\.layers\.(\d+)\.", name)
    return f"{m.group(1)[:3]}{int(m.group(2)):02d}" if m else None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("models", nargs="+")
    parser.add_argument("--base", default="openai/whisper-small")
    parser.add_argument("--out", default="results/weight-diff.json")
    args = parser.parse_args()
    base = load(args.base)
    deltas = {path: {k: v - base[k] for k, v in load(path).items() if k in base} for path in args.models}
    report = {}

    for path, delta in deltas.items():
        by_group, by_layer, ranks = defaultdict(lambda: [0.0, 0.0]), defaultdict(lambda: [0.0, 0.0]), defaultdict(list)
        for k, d in delta.items():
            g, layer = group(k), layer_of(k)
            by_group[g][0] += float(d.pow(2).sum()); by_group[g][1] += float(base[k].pow(2).sum())
            if layer:
                by_layer[layer][0] += float(d.pow(2).sum()); by_layer[layer][1] += float(base[k].pow(2).sum())
            if d.dim() == 2 and min(d.shape) >= 64 and "embed" not in k:
                s = torch.linalg.svdvals(d)
                ranks[g].append(float(s[:8].pow(2).sum() / s.pow(2).sum()))
        total = sum(v[0] for v in by_group.values()) ** 0.5 / sum(v[1] for v in by_group.values()) ** 0.5
        print(f"\n== {path}: overall relative change {100 * total:.2f}%")
        print(f"{'part':<30}{'change %':>9}{'top-8 energy':>14}")
        for g, (dd, ww) in sorted(by_group.items(), key=lambda kv: -kv[1][0] / max(kv[1][1], 1e-12)):
            r = sum(ranks[g]) / len(ranks[g]) if ranks[g] else None
            print(f"{g:<30}{100 * (dd / ww) ** 0.5:9.2f}" + (f"{100 * r:13.0f}%" if r is not None else ""))
        print("by layer (change %): " + "  ".join(f"{l} {100 * (dd / ww) ** 0.5:.1f}" for l, (dd, ww) in sorted(by_layer.items())))
        report[path] = dict(overall=total, groups={g: (dd / ww) ** 0.5 for g, (dd, ww) in by_group.items()},
                            layers={l: (dd / ww) ** 0.5 for l, (dd, ww) in by_layer.items()},
                            top8_energy={g: sum(r) / len(r) for g, r in ranks.items() if r})

    paths = list(deltas)
    for i in range(len(paths)):
        for j in range(i + 1, len(paths)):
            a, b = deltas[paths[i]], deltas[paths[j]]
            dot = sum(float((a[k] * b[k]).sum()) for k in a)
            na = sum(float(a[k].pow(2).sum()) for k in a) ** 0.5
            nb = sum(float(b[k].pow(2).sum()) for k in b) ** 0.5
            per_group = defaultdict(lambda: [0.0, 0.0, 0.0])
            for k in a:
                g = group(k)
                per_group[g][0] += float((a[k] * b[k]).sum())
                per_group[g][1] += float(a[k].pow(2).sum()); per_group[g][2] += float(b[k].pow(2).sum())
            print(f"\n== change direction: {paths[i]} vs {paths[j]}: cosine {dot / (na * nb):.3f}")
            for g, (d, x, y) in sorted(per_group.items()):
                print(f"  {g:<30}{d / max((x * y) ** 0.5, 1e-12):7.3f}")
            report[f"{paths[i]} | {paths[j]}"] = dict(cosine=dot / (na * nb),
                                                      groups={g: d / max((x * y) ** 0.5, 1e-12) for g, (d, x, y) in per_group.items()})
    json.dump(report, open(args.out, "w"), indent=1)


if __name__ == "__main__":
    main()
