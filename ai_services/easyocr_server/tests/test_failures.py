"""The typed failure answers of /ocr.

The test needs no GPU and no easyocr package: a stub module stands in for it. It runs in any
image with fastapi, numpy and Pillow, with this folder on PYTHONPATH.
"""

import base64
import io
import sys
import types

import pytest
from fastapi import HTTPException, Response
from PIL import Image


@pytest.fixture()
def service(monkeypatch):
    monkeypatch.setenv("HOOVER4_GPU_API_KEY", "test-key")
    stub = types.ModuleType("easyocr")

    class Reader:
        def __init__(self, codes, **kwargs):
            if "zz" in codes:
                raise ValueError("unknown code")
            if "ta" in codes:
                raise OSError("download failed")

        def readtext(self, image, **kwargs):
            return [([[0, 0], [10, 0], [10, 5], [0, 5]], "word", 0.9)]

    stub.Reader = Reader
    monkeypatch.setitem(sys.modules, "easyocr", stub)
    sys.modules.pop("easyocr_server", None)
    import easyocr_server
    monkeypatch.setattr(easyocr_server, "loadable_languages", lambda: ["en", "ta", "zz"])
    monkeypatch.setattr(easyocr_server, "_use_gpu", lambda: False)
    easyocr_server._readers.clear()
    return easyocr_server


def png():
    output = io.BytesIO()
    Image.new("RGB", (40, 20), "white").save(output, format="PNG")
    return output.getvalue()


def answer(service, data, languages="en"):
    request = service.OcrRequest(image_b64=base64.b64encode(data).decode(), languages=languages)
    try:
        return 200, service.ocr(request, Response())
    except HTTPException as exc:
        return exc.status_code, exc.detail


@pytest.mark.parametrize("data", [bytes(range(256)), png()[:30]])
def test_an_undecodable_image_is_a_file_cause(service, data):
    status, detail = answer(service, data)
    assert (status, detail["cause"], detail["stage"], detail["upstream_status"]) == (
        422, "undecodable_image", "ocr", 422)


def test_a_reader_that_cannot_be_built_is_a_service_cause(service):
    status, detail = answer(service, png(), "ta")
    assert (status, detail["cause"]) == (500, "reader_unavailable")


def test_an_unusable_language_set_is_a_service_cause(service):
    status, detail = answer(service, png(), "zz")
    assert (status, detail["cause"]) == (400, "language_set_unusable")


def test_a_missing_model_is_a_service_cause(service):
    status, detail = answer(service, png(), "xx")
    assert (status, detail["cause"]) == (400, "model_missing")


def test_an_image_over_the_byte_limit_names_the_limit(service, monkeypatch):
    monkeypatch.setattr(service, "OCR_MAX_IMAGE_BYTES", 10)
    status, detail = answer(service, png())
    assert (status, detail["cause"], detail["limit"]) == (413, "image_too_large", "image_bytes=10")


def test_an_image_over_the_pixel_limit_names_the_limit(service, monkeypatch):
    monkeypatch.setattr(service.Image, "MAX_IMAGE_PIXELS", 100)
    monkeypatch.setattr(service, "MAX_IMAGE_PIXELS", 200)
    status, detail = answer(service, png())
    assert (status, detail["cause"], detail["limit"]) == (413, "image_too_large", "image_pixels=200")


def test_a_decodable_image_is_read(service):
    status, result = answer(service, png())
    assert status == 200 and result.text == "word"
