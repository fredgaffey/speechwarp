"""Edit a fine-tuned Whisper directly: base + scale * (fine-tuned - base), with separate scales for the encoder
(where speed adaptation lives: weight_diff.py shows it in encoder layers 0-7) and the decoder plus token embeddings
(language and output format). No training.

    .venv/bin/python edit_weights.py runs/rb-zoom/best --enc 1.25 --dec 1.0 --out runs/edit-e125-d100
"""
import argparse

from transformers import WhisperForConditionalGeneration, WhisperProcessor


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("model")
    parser.add_argument("--base", default="openai/whisper-small")
    parser.add_argument("--enc", type=float, default=1.0, help="scale for the encoder's change")
    parser.add_argument("--dec", type=float, default=1.0, help="scale for the decoder's and embeddings' change")
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    base = WhisperForConditionalGeneration.from_pretrained(args.base).state_dict()
    model = WhisperForConditionalGeneration.from_pretrained(args.model)
    state = model.state_dict()
    for name, weight in state.items():
        if name not in base or not weight.is_floating_point():
            continue
        scale = args.enc if name.startswith("model.encoder.") else args.dec
        state[name] = base[name] + scale * (weight - base[name])
    model.load_state_dict(state)
    model.save_pretrained(args.out)
    WhisperProcessor.from_pretrained(args.model).save_pretrained(args.out)
    print(f"{args.out}: encoder change x{args.enc}, decoder change x{args.dec}")


if __name__ == "__main__":
    main()
