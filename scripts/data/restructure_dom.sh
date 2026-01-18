#!/usr/bin/env bash
set -euo pipefail

usage() {
  local script_name
  script_name=$(basename "$0")
  cat <<USAGE
Usage: $script_name [dom_root ...]

Reorganises DOM data directories into the structure "SYMBOL/YYYY/MM/DD" while
moving any .parquet files into the new location. The script looks for
directories that contain "symbol=..." (with optional nested "date=...")
anywhere beneath each <dom_root>. When no <dom_root> is provided the script
defaults to processing both "data/market-data/dom" and
"data/market-data/dom_metrics". The script is idempotent and will skip
directories that do not match the expected pattern.
USAGE
}

if [[ ${1:-} == "-h" || ${1:-} == "--help" ]]; then
  usage
  exit 0
fi

DEFAULT_DOM_ROOTS=("data/market-data/dom" "data/market-data/dom_metrics")

if [[ $# -gt 0 ]]; then
  DOM_ROOTS=("$@")
else
  DOM_ROOTS=("${DEFAULT_DOM_ROOTS[@]}")
fi

CURRENT_ROOT=

cleanup_empty_parents() {
  local path=$1
  while [[ -n "$CURRENT_ROOT" && "$path" != "$CURRENT_ROOT" && "$path" != / ]]; do
    if rmdir "$path" 2>/dev/null; then
      path=$(dirname "$path")
    else
      break
    fi
  done
}

move_parquet_files() {
  local source_dir=$1
  local target_root=$2
  local symbol=$3
  local date=$4

  if [[ -z "$symbol" || -z "$date" ]]; then
    return 1
  fi

  IFS='-' read -r year month day <<<"$date"

  if [[ -z "$year" || -z "$month" || -z "$day" ]]; then
    echo "Warning: Invalid date '$date' in '$source_dir'. Skipping." >&2
    return 1
  fi

  local target="$target_root/$symbol/$year/$month/$day"
  mkdir -p "$target"

  local moved_in_dir=false
  shopt -s nullglob
  for parquet in "$source_dir"/*.parquet; do
    [[ -e "$parquet" ]] || continue
    echo "Moving $(basename "$parquet") -> $target" >&2
    mv "$parquet" "$target/"
    moved_any=true
    moved_in_dir=true
  done
  shopt -u nullglob

  if [[ "$moved_in_dir" == false ]]; then
    echo "Info: No parquet files found in '$source_dir'." >&2
    return 1
  fi

  if rmdir "$source_dir" 2>/dev/null; then
    cleanup_empty_parents "$(dirname "$source_dir")"
  fi

  return 0
}

process_combined_dir() {
  local dir=$1
  local parent=$2
  local base
  base=$(basename "$dir")

  [[ "$base" == *"symbol="* && "$base" == *"date="* ]] || return 1

  local symbol date
  symbol=$(sed -E 's/.*symbol=([^,]+).*/\1/' <<<"$base")
  date=$(sed -E 's/.*date=([0-9]{4}-[0-9]{2}-[0-9]{2}).*/\1/' <<<"$base")

  if [[ -z "$symbol" || -z "$date" ]]; then
    echo "Warning: Could not parse symbol or date from '$base'. Skipping." >&2
    return 1
  fi

  if ! move_parquet_files "$dir" "$parent" "$symbol" "$date"; then
    return 1
  fi
}

process_nested_symbol_dir() {
  local dir=$1
  local parent=$2
  local base
  base=$(basename "$dir")

  [[ "$base" == symbol=* ]] || return 1

  local symbol=${base#symbol=}
  local handled=false

  shopt -s nullglob
  for date_dir in "$dir"/date=*; do
    [[ -d "$date_dir" ]] || continue
    local date_base=${date_dir##*/}
    local date=${date_base#date=}
    if move_parquet_files "$date_dir" "$parent" "$symbol" "$date"; then
      handled=true
    fi
  done
  shopt -u nullglob

  if [[ "$handled" == false ]]; then
    return 1
  fi

  if rmdir "$dir" 2>/dev/null; then
    cleanup_empty_parents "$parent"
  fi

  return 0
}

moved_any=false

for DOM_ROOT in "${DOM_ROOTS[@]}"; do
  if [[ ! -d "$DOM_ROOT" ]]; then
    echo "Info: Skipping '$DOM_ROOT' because it does not exist." >&2
    continue
  fi

  CURRENT_ROOT="$DOM_ROOT"

  while IFS= read -r -d '' dir; do
    parent=$(dirname "$dir")
    if process_combined_dir "$dir" "$parent"; then
      continue
    fi

    process_nested_symbol_dir "$dir" "$parent" || true
  done < <(find "$DOM_ROOT" -type d -name 'symbol=*' -print0)
done

if [[ "$moved_any" == false ]]; then
  echo "Info: No matching directories with parquet files were processed." >&2
fi
