def text_operators(fp8_ops):
    # This checkpoint uses the engine's quantized operators. Build only their
    # shapes, then let its state-dict loader bind the actual INT8 weights.
    # Allocating the throwaway FP32 Qwen matrices commits >100 GB on Windows.
    class TextOperators(fp8_ops):
        class Linear(fp8_ops.Linear):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **(kwargs | {"device": "meta"}))

        class Embedding(fp8_ops.Embedding):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **(kwargs | {"device": "meta"}))

    return TextOperators
