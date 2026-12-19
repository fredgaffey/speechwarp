"""Copy every downloaded book off the phone (Libation book server), resuming after any interruption.

    setsid nohup .venv/bin/python pull_books.py > data/books/pull.log 2>&1 < /dev/null &
"""
import json, os, time, urllib.request

PHONE = os.environ.get("PHONE", "http://10.0.20.18:8788")
OUT = os.path.expanduser("~/speedwhisper/data/books")
KEY = open(os.path.join(OUT, ".key")).read().strip()


def now():
    return time.strftime("%H:%M:%S")


def get(path, start=0):
    headers = {"Authorization": f"Bearer {KEY}"}
    if start:
        headers["Range"] = f"bytes={start}-"
    return urllib.request.urlopen(urllib.request.Request(PHONE + path, headers=headers), timeout=30)


def books():
    while True:
        try:
            return json.load(get("/books"))
        except Exception as error:
            print(f"{now()} phone not answering ({error}); retrying", flush=True)
            time.sleep(30)


listing = books()
json.dump(listing, open(os.path.join(OUT, "books.json"), "w"), indent=1)
print(f"{len(listing)} books, {sum(b['bytes'] for b in listing) / 1e9:.1f} GB, {sum(b['hours'] for b in listing):.0f} h", flush=True)
for book in sorted(listing, key=lambda b: b["bytes"]):
    path = os.path.join(OUT, book["id"] + ".m4b")
    while not (os.path.exists(path) and os.path.getsize(path) == book["bytes"]):
        have = os.path.getsize(path) if os.path.exists(path) else 0
        try:
            with get(f"/books/{book['id']}.m4b", have) as response, open(path, "ab") as out:
                while chunk := response.read(1 << 20):
                    out.write(chunk)
        except Exception as error:
            got = os.path.getsize(path) if os.path.exists(path) else 0
            print(f"{now()} {book['id']} stopped at {got / 1e6:.0f} of {book['bytes'] / 1e6:.0f} MB ({error}); retrying", flush=True)
            time.sleep(20)
    print(f"{now()} done {book['id']} {book['title']} ({book['hours']} h)", flush=True)
print("all books copied", flush=True)
