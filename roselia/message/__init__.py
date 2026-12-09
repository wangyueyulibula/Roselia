"""消息模型。"""

from roselia.message.chain import MessageChain, parse_cq
from roselia.message.segment import (
    At, Dice, Face, File, Forward, Image, Json, Location, Markdown, Mface,
    Music, Node, Poke, Record, Reply, Rps, Segment, Shake, Share, Text, Video,
    Xml, seg,
)

__all__ = [
    "MessageChain", "parse_cq", "Segment", "seg",
    "Text", "Image", "At", "Face", "Reply", "Record", "Video", "File",
    "Json", "Xml", "Forward", "Node", "Poke", "Dice", "Rps", "Shake",
    "Music", "Share", "Markdown", "Mface", "Location",
]
