"""Compose plain-text drafts while legacy catalogue selections remain supported."""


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
