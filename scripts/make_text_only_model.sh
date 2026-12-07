#!/usr/bin/env bash
# Derive a text-only Ollama model with a fixed context size from an installed one.
set -euo pipefail

if [ $# -lt 2 ] || [ $# -gt 3 ]; then
    echo "usage: $0 <source-model> <new-name> [num_ctx=4096]" >&2
    exit 2
fi
source_model=$1
new_name=$2
num_ctx=${3:-4096}

workdir=$(mktemp -d)
trap 'rm -rf "$workdir"' EXIT

ollama show "$source_model" --modelfile >"$workdir/source"

# The second FROM is the vision projector, and the DRAFT speculative-decoding model crashes Gemma on an 8 GB GPU.
# Lines inside a """ block are prompt text, not directives, so they pass through untouched.
awk '
    quoted { print; if (gsub(/"""/, "&") % 2) quoted = 0; next }
    /^#/ || /^DRAFT / || /^PARAMETER[ \t]+num_ctx[ \t]/ { next }
    /^LICENSE / { exit }
    /^FROM / && seen_from++ { next }
    { print; if (gsub(/"""/, "&") % 2) quoted = 1 }
' "$workdir/source" >"$workdir/Modelfile"
echo "PARAMETER num_ctx $num_ctx" >>"$workdir/Modelfile"

ollama create "$new_name" -f "$workdir/Modelfile"
