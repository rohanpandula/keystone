FROM ghcr.io/seearms/keystone-aio:0.1.15@sha256:edbf17f703b77809537f9f45d45488aa58a0e6e2b95e86be643410b29763989c
# Install the matching GPU wheel without leaving two packages owning the same files.
RUN python3 -m pip uninstall -y onnxruntime && \
    python3 -m pip install --no-cache-dir --only-binary=:all: 'onnxruntime-gpu[cuda,cudnn]==1.32.0' && \
    find /usr/local/lib/python3.12/site-packages/nvidia -type d -name lib > /etc/ld.so.conf.d/keystone-cuda.conf && \
    ldconfig && \
    python3 -c 'import onnxruntime as ort; assert "CUDAExecutionProvider" in ort.get_available_providers()'
COPY recognition_history.py /usr/local/lib/python3.12/site-packages/keystone/recognition_history.py
COPY history_sample.py archive_recognition.py /usr/local/lib/python3.12/site-packages/keystone/
COPY routing.py live_luna.py /usr/local/lib/python3.12/site-packages/keystone/
# Keep the original event callback, metadata, and image embeddings. Fail the
# build if upstream changes either integration point.
RUN python3 - <<'PY'
from pathlib import Path
import keystone
base = Path(keystone.__file__).parent
for name, before, after in [
    ('app.py', 'from .vlm import VisionClient', 'from .routing import RoutedVision as VisionClient'),
    ('worker.py', '            "description": "",', '            "description": await historical_caption(self, body, ready),'),
]:
    path = base / name
    src = path.read_text()
    assert src.count(before) == 1
    src = src.replace(before, after)
    if name == 'worker.py':
        original = "        await self._post_ram_callback(job.res_url, payload)\n        if thumb_tags"
        assert src.count(original) == 1
        src = src.replace(original, "        await historical_callback(self, job, ready, payload)\n        if thumb_tags")
        src += "\nfrom .recognition_history import historical_callback\n"
        anchor = '        if thumb_tags and self.on_indexed_delivery is not None:'
        assert src.count(anchor) == 1
        src = src.replace(anchor, '        record_delivery(payload)\n' + anchor)
        start = src.index("    async def _run_describe_image(")
        prefix, rest = src[:start], src[start:]
        marker = "        if skip_reason is not None:"
        assert marker in rest
        rest = rest.replace(marker, """        luna = await historical_caption(self, body, [(None, img_bytes)]) if skip_reason is None else ""
        if luna:
            vlm_result = VisionResult(description=luna)
        elif skip_reason is not None:""", 1)
        marker = "        if skip_reason is None:\n            self.caption_count"
        assert marker in rest
        rest = rest.replace(marker, "        if delivered and luna:\n            record_delivery(payload)\n" + marker, 1)
        src = prefix + rest + '\nfrom .routing import historical_caption, record_delivery\n'
    compile(src, str(path), 'exec')
    path.write_text(src)
from keystone.app import VisionClient
assert VisionClient.__name__ == 'RoutedVision'
PY
