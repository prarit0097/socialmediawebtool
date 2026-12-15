import os
from uuid import uuid4

from urllib3.filepost import encode_multipart_formdata


class MultipartUpload:
    """Build the small multipart headers in memory and stream one local file."""

    def __init__(self, fields, file_field, file_data):
        filename, self.file, content_type = file_data
        marker = uuid4().hex.encode("ascii")
        envelope, self.content_type = encode_multipart_formdata(
            {**fields, file_field: (filename, marker, content_type)}
        )
        self.prefix, self.suffix = envelope.split(marker, 1)
        self.size = os.fstat(self.file.fileno()).st_size - self.file.tell()

    def __len__(self):
        return len(self.prefix) + self.size + len(self.suffix)

    def __iter__(self):
        yield self.prefix
        remaining = self.size
        while remaining:
            chunk = self.file.read(min(remaining, 1024 * 1024))
            if not chunk:
                raise OSError("Cached upload file ended before its recorded size.")
            remaining -= len(chunk)
            yield chunk
        yield self.suffix
