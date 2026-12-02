import json
import logging
import os
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

API_URL = os.environ["QBIT_URL"].rstrip("/") + "/api/v2"
API_KEY = os.environ["API_QBIT"]

SOURCE_CATEGORY = "chaptarr-done"
TARGET_CATEGORY = "NaM-Seeding"
REQUIRED_TAG = "MyAnonAmouse"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)


def api_request(path, query=None, data=None):
    url = f"{API_URL}/{path}"
    if query:
        url += "?" + urlencode(query)

    method = "POST" if data is not None else "GET"
    body = None if data is None else urlencode(data).encode()
    logging.info("API request: %s %s", method, path)

    request = Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {API_KEY}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )

    try:
        with urlopen(request, timeout=30) as response:
            result = response.read()
            logging.info(
                "API response: %s %s, status=%s, bytes=%d",
                method,
                path,
                response.status,
                len(result),
            )
            return result
    except (HTTPError, URLError) as exc:
        logging.error(
            "API request failed: %s %s: %s",
            method,
            path,
            exc,
        )
        raise RuntimeError(
            f"qBittorrent API request failed: {path}: {exc}"
        ) from exc


logging.info(
    "Starting category mover: source=%s target=%s required_tag=%s",
    SOURCE_CATEGORY,
    TARGET_CATEGORY,
    REQUIRED_TAG,
)

torrents = json.loads(
    api_request(
        "torrents/info",
        query={
            "filter": "completed",
            "category": SOURCE_CATEGORY,
        },
    )
)

logging.info(
    "qBittorrent returned %d completed torrent(s) in category %s",
    len(torrents),
    SOURCE_CATEGORY,
)

hashes = []
for torrent in torrents:
    tags = {
        tag.strip()
        for tag in torrent.get("tags", "").split(",")
        if tag.strip()
    }

    if REQUIRED_TAG not in tags:
        logging.debug(
            "Skipping torrent name=%r hash=%s: required tag absent",
            torrent.get("name", "<unknown>"),
            torrent.get("hash", "<unknown>")[:12],
        )
        continue

    torrent_hash = torrent["hash"]
    logging.info(
        "Matched torrent: name=%r hash=%s category=%s tags=%s",
        torrent.get("name", "<unknown>"),
        torrent_hash[:12],
        torrent.get("category", "<unknown>"),
        sorted(tags),
    )
    hashes.append(torrent_hash)

if not hashes:
    logging.info("No matching torrents require category migration")
else:
    logging.info(
        "Moving %d torrent(s) from %s to %s",
        len(hashes),
        SOURCE_CATEGORY,
        TARGET_CATEGORY,
    )
    api_request(
        "torrents/setCategory",
        data={
            "hashes": "|".join(hashes),
            "category": TARGET_CATEGORY,
        },
    )
    logging.info(
        "Successfully moved %d torrent(s) to %s",
        len(hashes),
        TARGET_CATEGORY,
    )

logging.info("Category mover completed")
