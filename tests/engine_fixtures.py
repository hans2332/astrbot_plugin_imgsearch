"""离线上传样本与 multipart 请求断言。"""

from email.parser import BytesParser
from email.policy import default

IMAGE = b"fixture image bytes"


def multipart(request):
    assert request.method == "POST"
    content_type = request.headers["content-type"]
    assert content_type.startswith("multipart/form-data;")
    message = BytesParser(policy=default).parsebytes(
        f"Content-Type: {content_type}\r\n\r\n".encode() + request.content
    )
    fields = {}
    for part in message.iter_parts():
        key = part.get_param("name", header="content-disposition")
        fields.setdefault(key, []).append((part.get_filename(), part.get_content_type(), part.get_payload(decode=True)))
    return fields


def check_upload(request, file_field, extras=()):
    fields = multipart(request)
    assert fields.pop(file_field) == [("fixture.png", "image/png", IMAGE)]
    assert set(fields) == {key for key, _ in extras}
    for key, expected in extras:
        assert [value.decode() for _, _, value in fields[key]] == expected
