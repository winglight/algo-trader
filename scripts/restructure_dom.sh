#!/usr/bin/env bash
set -euo pipefail

usage() {
  local script_name
  script_name=$(basename "$0")
  cat <<USAGE
Usage: $script_name <dom_directory>

Renames DOM data directories from the pattern "symbol=XYZ,date=YYYY-MM-DD"
into the structure "XYZ/YYYY/MM/DD" while moving any .parquet files into the
new location. The script is idempotent and will skip directories that do not
match the expected pattern.
USAGE
}

if [[ ${1:-} == "-h" || ${1:-} == "--help" ]]; then
  usage
  exit 0
fi

if [[ $# -ne 1 ]]; then
  echo "Error: Expected exactly one argument." >&2
  echo >&2
  usage >&2
  exit 1
fi

DOM_ROOT=$1

if [[ ! -d "$DOM_ROOT" ]]; then
  echo "Error: '$DOM_ROOT' is not a directory." >&2
  exit 1
fi

shopt -s nullglob
trap 'shopt -u nullglob' EXIT

moved_any=false

for dir in "$DOM_ROOT"/*/; do
  [[ -d "$dir" ]] || continue
  dir=${dir%/}
  base=$(basename "$dir")

  [[ "$base" == *"symbol="* && "$base" == *"date="* ]] || continue

  symbol=$(sed -E 's/.*symbol=([^,]+).*/\1/' <<<"$base")
  date=$(sed -E 's/.*date=([0-9]{4}-[0-9]{2}-[0-9]{2}).*/\1/' <<<"$base")

  if [[ -z "$symbol" || -z "$date" ]]; then
    echo "Warning: Could not parse symbol or date from '$base'. Skipping." >&2
    continue
  fi

  IFS='-' read -r year month day <<<"$date"

  if [[ -z "$year" || -z "$month" || -z "$day" ]]; then
    echo "Warning: Invalid date '$date' in '$base'. Skipping." >&2
    continue
  fi

  target="$DOM_ROOT/$symbol/$year/$month/$day"
  mkdir -p "$target"

  moved_in_dir=false
  for parquet in "$dir"/*.parquet; do
    [[ -e "$parquet" ]] || continue
    echo "Moving $(basename "$parquet") -> $target" >&2
    mv "$parquet" "$target/"
    moved_any=true
    moved_in_dir=true
  done

  if [[ "$moved_in_dir" == false ]]; then
    echo "Info: No parquet files found in '$dir'." >&2
  fi

  if rmdir "$dir" 2>/dev/null; then
    :
  fi

done

if [[ "$moved_any" == false ]]; then
  echo "Info: No matching directories with parquet files were processed." >&2
fi
