# Vendored CLM components

Source: https://github.com/facebookresearch/context-language-models

Pinned commit: `483198229ab7b90c0eed4651306ab3b3505aaf50`.

Unmodified files:

- `context_string.py`: `clm/clm_harness/context_utils/context_string.py`
- `edit_gate.py`: `clm/clm_harness/context_env/edit_gate.py`

Upstream license: **CC BY-NC 4.0** (Attribution-NonCommercial).
The upstream `LICENSE` and `NOTICE` are included alongside these files.
The noncommercial condition applies to these upstream components; this integration
does not grant additional commercial rights.

Fagent imports these dependency-free components directly. It does not install or
execute Harbor, unrestricted bash tools, RL training, or the upstream serving
stack. `agent/context_management.py` is the Fagent adapter, not upstream code.
