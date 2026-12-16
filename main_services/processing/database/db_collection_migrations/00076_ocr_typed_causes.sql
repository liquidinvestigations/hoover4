-- An OCR service names the cause of a refused image. A detection row of a refused image holds
-- that cause and the size limit of the service that refused it. Empty in a row of an earlier
-- service without a typed answer, which means unknown.
-- NOTE: keep semicolons out of comment strings. The migration runner splits on that character.
ALTER TABLE ocr_detection ADD COLUMN IF NOT EXISTS cause LowCardinality(String) DEFAULT ''
    COMMENT 'undecodable_image or image_too_large in a rejected row, else empty';

ALTER TABLE ocr_detection ADD COLUMN IF NOT EXISTS size_limit String DEFAULT ''
    COMMENT 'engine/name=value of the limit that refused an image_too_large row, for example tesseract/image_bytes=67108864, else empty';

-- A disposition of the cause rejected_too_large holds the limit of the service that refused
-- the image. It is valid only while that service reports the same limit, so a changed limit
-- makes the file selectable again. A limit of a service that does not answer stays valid.
ALTER TABLE automatic_ocr_dispositions ADD COLUMN IF NOT EXISTS size_limit String DEFAULT ''
    COMMENT 'engine/name=value of the limit of a rejected_too_large disposition, else empty';

CREATE TABLE IF NOT EXISTS ocr_typed_causes_ready (ok UInt8) ENGINE = TinyLog;
