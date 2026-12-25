"""Compose bilingual copy from verified catalogue facts and the original stills."""
from postbridge.services.video_media import video_error


def _lines(subject, language):
    ru = language == "ru"
    return [
        (("Предмет" if ru else "Object"), subject["title"]),
        (("Датировка по каталогу" if ru else "Catalogue date"), subject["date"]["text"]),
        (("Вид предмета" if ru else "Object type"), subject["object_type"]),
        (("Автор по каталогу" if ru else "Catalogue creator"), subject.get("creator")),
        (("Материал и техника" if ru else "Medium"), subject.get("medium")),
    ]


def object_publication(subject, language):
    heading = "Из коллекции" if language == "ru" else "From the collection"
    return {"title": f"{heading}: {subject['title']}"[:100],
            "description": "\n".join(f"{label}: {value}." for label, value in _lines(subject, language) if value)}


def localized_object_scenes(subject, language, scenes):
    facts = [(label, value) for label, value in _lines(subject, language) if value]
    result = []
    for index, scene in enumerate(scenes):
        label, value = facts[index % len(facts)]
        # Keep the full source facts in the public description. Bounded on-screen
        # and spoken excerpts use the same source fact in both language versions.
        caption = f"{label}: {value}"[:180]
        narration = f"{label}: {value[:75].rstrip()}."
        result.append({**scene, "caption": caption, "narration_text": narration})
    return result


def verified_object_still_ids(bundle):
    frames = bundle["frames"]
    subject_id = bundle["subject"]["id"]
    if any(frame.get("subject_id") != subject_id for frame in frames):
        raise video_error("VIDEO_AI_INVALID_STORYBOARD", "Use only the verified images of the same catalogue object")
    return [frame["asset_id"] for frame in frames]
