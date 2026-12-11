# Generic zero-idle Cloud Run GPU fallback image (OpenAI-compatible llama.cpp CUDA server)
FROM nvidia/cuda:12.8.1-runtime-ubuntu24.04

ARG LLAMA_TAG=b13044
ENV DEBIAN_FRONTEND=noninteractive \
    PORT=8080 \
    MODEL_ID=fallback-llm \
    MODEL_DIR=/models

RUN apt-get update && apt-get install -y --no-install-recommends \
      aria2 ca-certificates curl libcurl4 libgomp1 tar \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /opt/llama /models \
    && curl -fSL "https://github.com/ggml-org/llama.cpp/releases/download/${LLAMA_TAG}/llama-${LLAMA_TAG}-bin-ubuntu-cuda-12.8-x64.tar.gz" -o /tmp/llama.tar.gz \
    && curl -fSL "https://github.com/ggml-org/llama.cpp/releases/download/${LLAMA_TAG}/cudart-llama-${LLAMA_TAG}-bin-ubuntu-cuda-12.8-x64.tar.gz" -o /tmp/cudart.tar.gz \
    && if [ "$LLAMA_TAG" = b13044 ]; then \
         printf '%s\n' \
           'df017777b559089b7fee6577c373fefab5d9a5d38d15804616119110368f2294  /tmp/llama.tar.gz' \
           'bcae1c98fa5b86603efb6a7a8f5e5742a4335c242f8502e6c6b92be3f9badf7e  /tmp/cudart.tar.gz' \
           | sha256sum -c -; \
       fi \
    && tar -xzf /tmp/llama.tar.gz -C /opt/llama \
    && tar -xzf /tmp/cudart.tar.gz -C /opt/llama \
    && rm -f /tmp/llama.tar.gz /tmp/cudart.tar.gz

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

EXPOSE 8080
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
