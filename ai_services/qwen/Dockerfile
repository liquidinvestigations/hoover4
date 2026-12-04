# check=skip=InvalidDefaultArgInFrom
# The image of hoover4-vllm: the vLLM Qwen4 image, pinned by digest.
# BASE_IMAGE has no default. deploy.py pins it in QWEN_BASE_IMAGE, and
# ai_services/compose/vllm.yaml passes it in. A change of BASE_IMAGE changes the image tag
# QWEN_IMAGE with it.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}

ARG BASE_IMAGE
LABEL io.github.hoover4.qwen4-35b-a3b.base="${BASE_IMAGE}"
