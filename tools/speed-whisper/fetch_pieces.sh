#!/bin/bash
# Runs on the Mac: copies book pieces the phone uploaded to speechwarp.pebnum.com (test:book / test:books) to deb,
# as data/books/ID/NNN-of-MMM.m4a, and writes data/books/pieces.json once a book's pieces are all there.
# The admin key stays on the Mac.  Loops until stopped; every 2 minutes looks for new pieces.
SW=~/random_stuff/open_audible/Server/speechwarp/sw
DEVICE=${1:-ios-8f6fb2aa}
while true; do
  keys=$("$SW" files "$DEVICE" 2>/dev/null | python3 -c '
import re, sys
for line in sys.stdin:  # sw files prints: uploaded  size  key
    parts = line.split()
    m = re.search(r"book-([A-Za-z0-9]+)-(\d+)-of-(\d+)\.m4a$", parts[-1]) if len(parts) >= 3 else None
    if m: print(parts[-1], m[1], m[2], m[3], parts[1])' 2>/dev/null)
  have=$(ssh deb 'cd ~/speedwhisper/data/books 2>/dev/null && find . -name "*.m4a" -printf "%P %s\n"')
  while read -r key id n of size; do
    [ -z "$key" ] && continue
    grep -qx "$id/$n-of-$of.m4a $size" <<<"$have" && continue
    curl -sf -H "Authorization: Bearer $(cat ~/.config/speechwarp/admin-key)" \
      "https://speechwarp.pebnum.com/admin/files/$key" \
      | ssh deb "mkdir -p ~/speedwhisper/data/books/$id && cat > ~/speedwhisper/data/books/$id/.part && mv ~/speedwhisper/data/books/$id/.part ~/speedwhisper/data/books/$id/$n-of-$of.m4a" \
      && echo "$(date +%T) got $id $n of $of"
  done <<<"$keys"
  # books.json: every book whose pieces are all present (hours = pieces x 0.5)
  ssh deb 'cd ~/speedwhisper/data/books && python3 - <<"EOF"
import glob, json, os
books = []
for d in sorted(glob.glob("*/")):
    pieces = sorted(glob.glob(d + "*-of-*.m4a"))
    if pieces and len(pieces) == int(pieces[0].split("-of-")[1][:-4]):
        books.append({"id": d[:-1], "title": d[:-1], "author": None, "pieces": len(pieces), "hours": len(pieces) * 0.5})
json.dump(books, open("pieces.json", "w"), indent=1)
EOF'
  "$SW" commands 2>/dev/null | grep -q "Books: all sent" && ssh deb 'grep -q "all books copied" ~/speedwhisper/data/books/pull.log 2>/dev/null || echo "all books copied" >> ~/speedwhisper/data/books/pull.log'
  sleep 120
done
