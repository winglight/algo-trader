#!/bin/sh
set -e

roots="/app/frontend/src /app/packages/ui-kit/src"

for root in $roots; do
  if [ -d "$root" ]; then
    find "$root" -type f \( -name "*.js" -o -name "*.jsx" -o -name "*.ts" -o -name "*.tsx" -o -name "*.css" \) | while read -r file; do
      awk '
      BEGIN{inb=0}
      {
        l=$0
        if (inb==1) {
          idx=index(l,"*/");
          if (idx>0) {
            l=substr(l,idx+2)
            inb=0
          } else {
            next
          }
        }
        while (1) {
          start=index(l,"/*");
          if (start>0) {
            end=index(substr(l,start+2),"*/");
            if (end>0) {
              end=start+2+end-1;
              l=substr(l,1,start-1) substr(l,end+2)
              continue
            } else {
              l=substr(l,1,start-1)
              inb=1
              break
            }
          } else { break }
        }
        if (l ~ /^[[:space:]]*\/\/.*$/) { next }
        print l
      }' "$file" > "$file.tmp" && mv "$file.tmp" "$file"
    done
  fi
done