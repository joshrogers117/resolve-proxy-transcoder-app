#!/usr/bin/env python3
"""Insert or update a Sparkle 2 release item in appcast.xml."""

from __future__ import annotations

import argparse
import email.utils
from pathlib import Path
import xml.etree.ElementTree as ET

SPARKLE_NS = "http://www.andymatuschak.org/xml-namespaces/sparkle"
DC_NS = "http://purl.org/dc/elements/1.1/"

ET.register_namespace("sparkle", SPARKLE_NS)
ET.register_namespace("dc", DC_NS)


def _sparkle(tag: str) -> str:
    return f"{{{SPARKLE_NS}}}{tag}"


def update_appcast(
    appcast_path: Path,
    *,
    short_version: str,
    build_version: str,
    download_url: str,
    ed_signature: str,
    length: int,
    min_system_version: str = "14.0",
    release_notes_url: str | None = None,
    title: str | None = None,
) -> None:
    if appcast_path.exists():
        tree = ET.parse(appcast_path)
        root = tree.getroot()
    else:
        root = ET.Element("rss", {"version": "2.0"})
        channel = ET.SubElement(root, "channel")
        ET.SubElement(channel, "title").text = "Proxy Transcoder"
        ET.SubElement(channel, "link").text = "https://github.com/joshrogers117/resolve-proxy-transcoder-app"
        ET.SubElement(channel, "description").text = "Updates for Proxy Transcoder"
        ET.SubElement(channel, "language").text = "en"
        tree = ET.ElementTree(root)

    channel = root.find("channel")
    if channel is None:
        raise ValueError(f"{appcast_path} is missing a <channel> element")

    # Remove any existing item for the same build or short version so re-running is idempotent.
    for existing in list(channel.findall("item")):
        v_el = existing.find(_sparkle("version"))
        sv_el = existing.find(_sparkle("shortVersionString"))
        if (v_el is not None and v_el.text == build_version) or (
            sv_el is not None and sv_el.text == short_version
        ):
            channel.remove(existing)

    item = ET.Element("item")
    ET.SubElement(item, "title").text = title or f"Version {short_version}"
    ET.SubElement(item, "pubDate").text = email.utils.formatdate(usegmt=True)
    ET.SubElement(item, _sparkle("version")).text = build_version
    ET.SubElement(item, _sparkle("shortVersionString")).text = short_version
    ET.SubElement(item, _sparkle("minimumSystemVersion")).text = min_system_version
    if release_notes_url:
        ET.SubElement(item, _sparkle("releaseNotesLink")).text = release_notes_url

    ET.SubElement(
        item,
        "enclosure",
        {
            "url": download_url,
            "length": str(length),
            "type": "application/octet-stream",
            _sparkle("edSignature"): ed_signature,
        },
    )

    # Insert newest release before any older <item> elements.
    insert_idx = len(list(channel))
    for idx, child in enumerate(list(channel)):
        if child.tag == "item":
            insert_idx = idx
            break
    channel.insert(insert_idx, item)

    ET.indent(tree, space="  ")
    appcast_path.write_text(
        '<?xml version="1.0" encoding="utf-8"?>\n'
        + ET.tostring(root, encoding="unicode")
        + "\n",
        encoding="utf-8",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Update Sparkle appcast.xml with a new release.")
    parser.add_argument("--appcast", type=Path, required=True)
    parser.add_argument("--short-version", required=True)
    parser.add_argument("--build-version", required=True)
    parser.add_argument("--url", required=True)
    parser.add_argument("--ed-signature", required=True)
    parser.add_argument("--length", type=int, required=True)
    parser.add_argument("--min-system-version", default="14.0")
    parser.add_argument("--release-notes-url")
    parser.add_argument("--title")
    args = parser.parse_args()

    update_appcast(
        args.appcast,
        short_version=args.short_version,
        build_version=args.build_version,
        download_url=args.url,
        ed_signature=args.ed_signature,
        length=args.length,
        min_system_version=args.min_system_version,
        release_notes_url=args.release_notes_url,
        title=args.title,
    )


if __name__ == "__main__":
    main()
