"""
Embedding service using sentence-transformers.

Uses model configured via settings.embedding_model for local embedding generation.
Model files are cached at settings.embedding_cache_dir to save internal disk space.

NOTE: sentence_transformers is imported lazily to avoid slow startup.
This allows tests to import this module without loading the ML library.
"""
import copy
import errno
import fcntl
import logging
import os
import threading
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from config.settings import settings

logger = logging.getLogger(__name__)

# GPU error keywords — shared between load-time and encode-time fallback
_GPU_ERROR_KEYWORDS = ("hip", "cuda", "out of memory", "invalid device", "gpu hang")

# How long the CPU copy used by query embeddings may sit unused before a query
# that gets the GPU lock releases it.
_CPU_COPY_IDLE_RELEASE_SECONDS = 600.0

# Serializes model loads across every EmbeddingService in the process; a load
# may swap os.environ (see _load_with_offline_retry).
_LOAD_LOCK = threading.Lock()

# Outcomes of _acquire_gpu_lock(). See its docstring.
_LOCK_ACQUIRED = "acquired"
_LOCK_DISABLED = "disabled"
_LOCK_ERROR = "error"
_LOCK_TIMEOUT = "timeout"

# Network error keywords — model load tries to check HF for updates even when
# the snapshot is already cached. We retry offline if any of these fire.
_NETWORK_ERROR_KEYWORDS = (
    "huggingface.co",
    "max retries exceeded",
    "name or service not known",
    "temporary failure in name resolution",
    "connection refused",
    "connection timed out",
    "connection reset",
    "name resolution",
    "getaddrinfo",
    "dns",
)


def _looks_like_network_error(exc: BaseException) -> bool:
    """Return True if the exception looks like a transient network failure."""
    msg = str(exc).lower()
    if any(kw in msg for kw in _NETWORK_ERROR_KEYWORDS):
        return True
    # huggingface_hub raises specific subclasses for offline / network issues;
    # fall back to module name matching to avoid importing it at module load.
    cls_module = type(exc).__module__ or ""
    if cls_module.startswith("huggingface_hub") or cls_module.startswith("requests"):
        return True
    return False

if TYPE_CHECKING:
    from sentence_transformers import SentenceTransformer


# Most tokens one character can become (a four-byte character as byte tokens);
# with the slack for special tokens it bounds which texts can reach the ceiling.
_MAX_TOKENS_PER_CHAR = 4
_SPECIAL_TOKEN_SLACK = 8


# Model dimension lookup (for known models)
MODEL_DIMENSIONS = {
    "all-MiniLM-L6-v2": 384,
    "all-mpnet-base-v2": 768,
    "Alibaba-NLP/gte-Qwen2-1.5B-instruct": 1536,
    "BAAI/bge-large-en-v1.5": 1024,
    "mixedbread-ai/mxbai-embed-large-v1": 1024,
}


# Seconds between SDMA queue readings while a model load waits for one.
_SDMA_POLL_SECONDS = 15.0


class EmbeddingService:
    """Service for generating text embeddings."""

    def __init__(self, model_name: str = None, cache_dir: str = None):
        """
        Initialize embedding service.

        Args:
            model_name: Name of the sentence-transformers model to use.
            cache_dir: Directory to cache model files (defaults to settings).
        """
        self.model_name = model_name or settings.embedding_model
        self.cache_dir = cache_dir or getattr(settings, 'embedding_cache_dir', None) or None
        self._model: Any = None
        self._force_cpu: bool = False
        # A CPU copy that query embeddings use while another process holds the
        # GPU lock; the GPU model stays the primary (see _encode_query_on_cpu).
        self._cpu_model: Any = None
        self._cpu_model_last_used: float = 0.0
        self._ceiling: int | None = None
        self._length_tokenizer: Any = None
        # Guards the primary model: its load, every encode on it, and the
        # switch to CPU. Embedding calls arrive from many worker threads, so
        # this keeps them from racing the (meta-device) model init ("Cannot
        # copy out of meta tensor"), sharing the model's tokenizer ("Already
        # borrowed"), or publishing a GPU model after the switch to CPU.
        # Reentrant because an encode under it loads the model through
        # ``self.model``.
        self._model_lock = threading.RLock()
        # Guards the CPU copy the same way (see _encode_query_on_cpu).
        self._cpu_copy_lock = threading.Lock()

    @property
    def using_cpu_fallback(self) -> bool:
        """True once this process has fallen back from the GPU to the CPU."""
        return self._force_cpu

    @property
    def model(self) -> "SentenceTransformer":
        """Lazy-load the model, falling back to CPU if GPU fails."""
        if self._model is None:
            with self._model_lock:
                if self._model is None:
                    self._load_model()
        return self._model

    def _load_model(self) -> None:
        """Construct the SentenceTransformer (caller holds ``self._model_lock``)."""
        from sentence_transformers import SentenceTransformer

        if not self._force_cpu and not self._wait_for_sdma_queue(settings.embedding_sdma_wait_seconds):
            logger.warning(
                "Embedding on the CPU for this process: other processes still hold "
                f"every GPU SDMA queue after {settings.embedding_sdma_wait_seconds}s"
            )
            from api.services.service_health import record_degradation
            record_degradation(
                "embedding_gpu", "load", "cpu_fallback",
                "no free GPU SDMA queue",
            )
            self._force_cpu = True

        try:
            import torch
            load_kwargs = dict(
                model_name_or_path=self.model_name,
                cache_folder=self.cache_dir,
                model_kwargs={"dtype": torch.float16},
                local_files_only=True,
            )
            if self._force_cpu:
                load_kwargs["device"] = "cpu"

            self._model = self._load_with_offline_retry(SentenceTransformer, load_kwargs)
            self._apply_sequence_ceiling(self._model)
            from api.services.service_health import mark_service_healthy
            mark_service_healthy("embedding_model")
        except RuntimeError as e:
            # GPU errors (HIP OOM, GPU hang, invalid device) — fall back to CPU
            error_msg = str(e).lower()
            if any(kw in error_msg for kw in _GPU_ERROR_KEYWORDS):
                logger.warning(f"GPU embedding load failed ({e}), falling back to CPU")
                try:
                    cpu_kwargs = dict(
                        model_name_or_path=self.model_name,
                        cache_folder=self.cache_dir,
                        device="cpu",
                        local_files_only=True,
                    )
                    self._model = self._load_with_offline_retry(SentenceTransformer, cpu_kwargs)
                    self._apply_sequence_ceiling(self._model)
                    self._force_cpu = True
                    from api.services.service_health import mark_service_healthy
                    mark_service_healthy("embedding_model")
                except Exception as cpu_err:
                    from api.services.service_health import mark_service_failed, Severity
                    mark_service_failed("embedding_model", f"CPU fallback also failed: {cpu_err}", Severity.CRITICAL)
                    raise
            else:
                from api.services.service_health import mark_service_failed, Severity
                mark_service_failed("embedding_model", str(e), Severity.CRITICAL)
                raise
        except Exception as e:
            # Non-GPU errors — no fallback
            from api.services.service_health import mark_service_failed, Severity
            mark_service_failed("embedding_model", str(e), Severity.CRITICAL)
            raise

    @staticmethod
    def _sdma_queue_free() -> bool:
        """Whether the GPU has an SDMA queue for one more process context.

        A host without a reading (no AMD GPU, no KFD) counts as free.
        """
        from api.services.gpu_memory import get_sdma_queue_headroom

        headroom = get_sdma_queue_headroom()
        return headroom is None or headroom[0] < headroom[1]

    def _wait_for_sdma_queue(self, timeout: float) -> bool:
        """Wait up to ``timeout`` seconds for a free SDMA queue; True once one is."""
        deadline = time.monotonic() + timeout
        logged = False
        while not self._sdma_queue_free():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if not logged:
                logger.info("Every GPU SDMA queue is held; waiting before loading the embedding model")
                logged = True
            time.sleep(min(_SDMA_POLL_SECONDS, remaining))
        return True

    def _apply_sequence_ceiling(self, model) -> None:
        """Cap the model's input length at ``settings.embedding_max_seq_length``.

        A model whose own limit is lower keeps it. ``self._ceiling`` records the
        cap only when it is the binding limit, so truncation is reported only
        when it comes from this setting rather than from the model.
        """
        ceiling = settings.embedding_max_seq_length
        native = getattr(model, "max_seq_length", None)
        self._length_tokenizer = None
        if isinstance(native, int) and native > ceiling:
            model.max_seq_length = ceiling
            self._ceiling = ceiling
            self._length_tokenizer = self._private_tokenizer(model)
        else:
            self._ceiling = None

    @staticmethod
    def _private_tokenizer(model):
        """A copy of the model's tokenizer for measuring input length, or None.

        The model's own tokenizer is shared by every thread that encodes, and
        each encode sets its truncation and padding on it, which a concurrent
        call with different settings contends with ("Already borrowed"). The
        copy is fixed to no truncation and no padding, so measuring never
        writes to it and never touches the shared one.
        """
        try:
            private = copy.deepcopy(model.tokenizer)
            private.backend_tokenizer.no_truncation()
            private.backend_tokenizer.no_padding()
            return private
        except Exception:
            logger.debug("No private tokenizer for input length checks", exc_info=True)
            return None

    def _warn_if_truncated(self, data) -> None:
        """Log (counts only, never text) when ``data`` exceeds the ceiling.

        Called once the encoding model is loaded, since loading sets the ceiling.
        """
        if self._ceiling is None or self._length_tokenizer is None:
            return
        try:
            texts = [data] if isinstance(data, str) else list(data)
            # A text this short cannot reach the ceiling, so queries cost nothing.
            texts = [t for t in texts if len(t) * _MAX_TOKENS_PER_CHAR + _SPECIAL_TOKEN_SLACK > self._ceiling]
            if not texts:
                return
            ids = self._length_tokenizer(texts, verbose=False)["input_ids"]
            longest = max(len(i) for i in ids)
            over = sum(len(i) > self._ceiling for i in ids)
            if over:
                logger.warning(
                    "Embedding input over the %d-token ceiling: %d of %d long texts, longest %d "
                    "tokens; the excess is left out of the vector (the stored text is unchanged)",
                    self._ceiling, over, len(texts), longest,
                )
        except Exception:
            logger.debug("Could not check embedding input length", exc_info=True)

    def _load_with_offline_retry(self, st_cls, load_kwargs: dict):
        """Load the SentenceTransformer, retrying with HF_HUB_OFFLINE=1 on network errors.

        Sentence-transformers contacts HuggingFace at startup to check for
        updates even when the snapshot is already cached locally. Past
        outages — including the 2026-05-23 DNS retry storm that took down the
        whole vault reindex — bubble up as ConnectionError / DNS failures and
        kill the load. When the model is already cached on disk, the right
        behaviour is to skip the network probe entirely.

        Thread safety: mutates ``os.environ`` for the duration of the retry.
        Every load runs under the module-wide ``_LOAD_LOCK``, so the env swap
        can't race a concurrent load, and the try/finally restores it before
        the lock is released.
        """
        with _LOAD_LOCK:
            return self._load_with_offline_retry_locked(st_cls, load_kwargs)

    def _load_with_offline_retry_locked(self, st_cls, load_kwargs: dict):
        """``_load_with_offline_retry`` body; the caller holds ``_LOAD_LOCK``."""
        try:
            return st_cls(**load_kwargs)
        except Exception as exc:
            if not _looks_like_network_error(exc):
                raise
            logger.warning(
                f"Embedding model load failed with network error ({exc.__class__.__name__}: {exc}). "
                "Retrying with HF_HUB_OFFLINE=1 to skip the upstream version check."
            )
            prev_offline = os.environ.get("HF_HUB_OFFLINE")
            prev_tf_offline = os.environ.get("TRANSFORMERS_OFFLINE")
            os.environ["HF_HUB_OFFLINE"] = "1"
            os.environ["TRANSFORMERS_OFFLINE"] = "1"
            try:
                model = st_cls(**load_kwargs)
            finally:
                # Restore env so other components keep their previous behaviour.
                if prev_offline is None:
                    os.environ.pop("HF_HUB_OFFLINE", None)
                else:
                    os.environ["HF_HUB_OFFLINE"] = prev_offline
                if prev_tf_offline is None:
                    os.environ.pop("TRANSFORMERS_OFFLINE", None)
                else:
                    os.environ["TRANSFORMERS_OFFLINE"] = prev_tf_offline
            try:
                from api.services.service_health import record_degradation
                record_degradation(
                    "embedding_model", "load", "offline_cache",
                    f"HF network unreachable: {exc}",
                )
            except Exception:
                pass
            return model

    @contextmanager
    def _acquire_gpu_lock(self, timeout: float | None = None):
        """Cross-process lock serializing GPU embedding across all LifeOS
        processes (API server, agent worker, nightly sync, ad-hoc scripts).

        This host's iGPU has only 8 SDMA queues. If several processes each try
        to grab GPU compute queues at the same time (e.g. the API server and a
        manual reindex both embedding on GPU), the kernel logs "No more SDMA
        queue to allocate" and the amdgpu driver has, on this host, wedged into
        an unrecoverable freeze requiring a hard reboot — a per-call batch-size
        cap elsewhere only partially addresses this (that cap bounds the
        size of one call; it does nothing about multiple concurrent callers).

        Implementation: ``fcntl.flock`` on a well-known file
        (``settings.embedding_gpu_lock_path``), not a named semaphore, a
        lockfile-with-PID, or a DB row. flock is the right tool here because:
          - It is released automatically by the kernel if the holding process
            dies or is killed (crash, OOM-kill, SIGKILL) — no staleness
            detection or cleanup logic is needed, unlike a PID file or a lock
            row in SQLite that a dead writer can leave held forever.
          - It needs no extra infrastructure: no server, no port, no schema —
            just a file, which fits a single-host coordination problem.
          - It works across independent processes (unlike ``threading.Lock``,
            which only serializes within one process, not across processes:
            ``self._model_lock`` and ``self._cpu_copy_lock`` handle the
            in-process case).

        Bounded wait: gives up after ``timeout`` seconds (default
        ``settings.embedding_gpu_lock_timeout_seconds``) and yields
        ``_LOCK_TIMEOUT`` rather than waiting forever behind a stuck or
        long-running holder. The caller treats a timeout as "someone else is
        actively using the GPU" and falls back to CPU instead of piling on.
        Query embeddings pass the short
        ``settings.embedding_query_gpu_lock_timeout_seconds``.

        Defensive: any error opening or locking the file (permissions, missing
        parent dir, disk full, an fcntl-less platform) logs a warning and
        yields ``_LOCK_ERROR``. This is a different outcome from timeout on
        purpose — an error means the *locking mechanism* is unavailable, not
        that another process holds the GPU, so the caller proceeds on GPU
        unserialized rather than needlessly forcing CPU. Serializing GPU access
        reduces the risk of a driver freeze; failing (or forcibly downgrading)
        an embed because a lock file couldn't be opened would be strictly worse.
        """
        if not settings.embedding_gpu_lock_enabled or not settings.embedding_gpu_lock_path:
            yield _LOCK_DISABLED
            return

        # Resolve a relative lock path against the PROJECT ROOT, not the
        # process cwd. Every LifeOS service pins cwd via systemd
        # WorkingDirectory, but an ad-hoc `python scripts/...` run from
        # elsewhere would otherwise open a *different* lock file and serialize
        # against nobody — the exact kind of silent no-op this lock exists to
        # prevent. An absolute setting is honoured as-is.
        lock_path = settings.embedding_gpu_lock_path
        if not os.path.isabs(lock_path):
            project_root = os.path.dirname(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            )
            lock_path = os.path.join(project_root, lock_path)
        fd = None
        try:
            lock_dir = os.path.dirname(lock_path)
            if lock_dir:
                os.makedirs(lock_dir, exist_ok=True)
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        except OSError as e:
            logger.warning(
                f"Could not open GPU embedding lock file {lock_path!r} ({e}); "
                "proceeding without cross-process serialization"
            )
            yield _LOCK_ERROR
            return

        acquired = False
        try:
            if timeout is None:
                timeout = settings.embedding_gpu_lock_timeout_seconds
            deadline = time.monotonic() + timeout
            outcome = _LOCK_ERROR
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    outcome = _LOCK_ACQUIRED
                    break
                except OSError as e:
                    if e.errno not in (errno.EACCES, errno.EAGAIN):
                        logger.warning(
                            f"Unexpected error acquiring GPU embedding lock ({e}); "
                            "proceeding without cross-process serialization"
                        )
                        outcome = _LOCK_ERROR
                        break
                    if time.monotonic() >= deadline:
                        logger.warning(
                            f"Timed out after {timeout}s waiting for the GPU "
                            f"embedding lock ({lock_path}); another process is "
                            "likely embedding on the GPU right now"
                        )
                        outcome = _LOCK_TIMEOUT
                        break
                    time.sleep(0.25)
            yield outcome
        finally:
            if acquired:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass

    def _encode(self, model, data, **kwargs):
        """``model.encode`` after reporting any input the ceiling will trim.

        The caller holds the lock that guards ``model``.
        """
        self._warn_if_truncated(data)
        return model.encode(data, **kwargs)

    def _encode_on_primary(self, data, **kwargs):
        """Encode on the primary model, falling back to CPU on a GPU error.

        Holds ``self._model_lock`` for the whole call, so one encode at a time
        uses the primary model and its tokenizer, and a switch to CPU cannot
        interleave with a load or an encode. Callers that may run on the GPU
        hold the cross-process GPU lock already; the model lock is never held
        while waiting for it.
        """
        with self._model_lock:
            try:
                return self._encode(self.model, data, **kwargs)
            except RuntimeError as e:
                error_msg = str(e).lower()
                if self._force_cpu or not any(kw in error_msg for kw in _GPU_ERROR_KEYWORDS):
                    raise  # Already on CPU or not a GPU error

                logger.warning(f"GPU encode failed ({e}), reloading model on CPU")
                from api.services.service_health import record_degradation
                record_degradation(
                    "embedding_gpu", "encode", "cpu_fallback",
                    f"GPU encode error: {e}",
                )
                self._model = None
                self._force_cpu = True
                return self._encode(self.model, data, **kwargs)
            finally:
                self._release_cached_gpu_memory()

    def _release_cached_gpu_memory(self) -> None:
        """Return the allocator's cached GPU blocks to the device after an encode.

        PyTorch keeps the activation memory of the largest batch it has seen
        reserved for reuse. In the long-lived API process that reservation
        sits on the shared iGPU between encodes, starving the local LLM and
        other GPU clients, so it is handed back once the encode finishes. The
        model weights stay loaded; the next encode allocates afresh.
        """
        if self._force_cpu:
            return
        try:
            import torch

            if torch.cuda.is_available() and torch.cuda.is_initialized():
                torch.cuda.empty_cache()
        except Exception as exc:  # pragma: no cover - best effort
            logger.debug("Could not release cached GPU memory: %s", exc)

    def _move_to_cpu_and_encode(self, data, **kwargs):
        """Switch the whole process to CPU, then encode on it."""
        with self._model_lock:
            if not self._force_cpu:
                logger.warning(
                    "Falling back to CPU embeddings for this process because "
                    "the GPU embedding lock was not acquired in time"
                )
                self._model = None
                self._force_cpu = True
            return self._encode(self.model, data, **kwargs)

    def _encode_query_on_cpu(self, data, **kwargs):
        """Encode one query on the CPU copy, leaving the GPU model in place.

        A query is small, so it costs little on the CPU, and the service keeps
        using the GPU for every call that gets the lock. That is why a query
        timeout does not move the whole process to CPU: in the long-lived API
        process that would last until the next restart.

        ``self._cpu_copy_lock`` covers the load, the encode, and the idle
        release, so concurrent queries take turns on the copy and its
        tokenizer, the copy loads once, and it is never freed while in use.
        """
        if self._force_cpu:
            return self._encode_on_primary(data, **kwargs)
        with self._cpu_copy_lock:
            if self._cpu_model is None:
                from sentence_transformers import SentenceTransformer

                model = self._load_with_offline_retry(SentenceTransformer, dict(
                    model_name_or_path=self.model_name,
                    cache_folder=self.cache_dir,
                    device="cpu",
                    local_files_only=True,
                ))
                self._apply_sequence_ceiling(model)
                self._cpu_model = model
            self._cpu_model_last_used = time.monotonic()
            return self._encode(self._cpu_model, data, **kwargs)

    def _release_idle_cpu_model(self) -> None:
        """Drop the CPU copy once it has gone unused for a while.

        Runs at the start of every embedding call. The copy is a second full
        model in RAM, so it is kept only while the GPU lock is contended; the
        idle window stops a run of alternating lock outcomes during a long
        batch job from reloading it on every other query. A copy in use holds
        ``self._cpu_copy_lock``, so it is skipped rather than waited for.
        """
        if self._cpu_model is None:
            return
        if not self._cpu_copy_lock.acquire(blocking=False):
            return
        try:
            if (
                self._cpu_model is not None
                and time.monotonic() - self._cpu_model_last_used >= _CPU_COPY_IDLE_RELEASE_SECONDS
            ):
                self._cpu_model = None
        finally:
            self._cpu_copy_lock.release()

    def _encode_with_fallback(self, data, query: bool = False, **kwargs):
        """Encode with GPU→CPU fallback on RuntimeError, serialized against
        other processes' GPU embedding via a cross-process lock.

        If the model was loaded on GPU and encode() raises a GPU error,
        the model is reloaded on CPU and the encode is retried.

        ``query`` marks a request-path embedding (a search query). It waits
        only ``settings.embedding_query_gpu_lock_timeout_seconds`` for the GPU
        lock and, on timeout, encodes this one call on a CPU copy of the model.
        Other calls (indexing, batch jobs) wait
        ``settings.embedding_gpu_lock_timeout_seconds`` and, on timeout, move
        the whole process to CPU.

        The GPU lock wait holds no in-process lock, so a batch call waiting
        minutes for it never delays a query's CPU path.
        """
        # Bound the batch so a large document's chunks are encoded in small
        # groups instead of one giant allocation. An unbounded batch of a
        # multi-MB note's chunks spiked ~10GB of VRAM in a single call, which
        # exhausted the gfx1151 iGPU's SDMA queues and froze the host.
        # This is semantically neutral: batching changes only peak memory, not
        # the resulting vectors. Callers may still override batch_size.
        kwargs.setdefault("batch_size", settings.embedding_batch_size)
        self._release_idle_cpu_model()

        if self._force_cpu:
            # Already on CPU: nothing to serialize across processes (the lock
            # only protects concurrent GPU access), so skip the flock.
            return self._encode_on_primary(data, **kwargs)

        if query and self._model is None and not self._sdma_queue_free():
            # Loading the GPU model now would wait for a queue; a query encodes
            # on the CPU copy instead and leaves the GPU load to a later call.
            return self._encode_query_on_cpu(data, **kwargs)

        lock_timeout = settings.embedding_query_gpu_lock_timeout_seconds if query else None
        with self._acquire_gpu_lock(lock_timeout) as outcome:
            if outcome == _LOCK_TIMEOUT and query:
                logger.warning(
                    "Encoding this query on CPU because the GPU embedding lock "
                    "was not acquired in time"
                )
                return self._encode_query_on_cpu(data, **kwargs)

            if outcome == _LOCK_TIMEOUT:
                # Another process is very likely on the GPU right now. Rather
                # than encode on top of it (the concurrent-access pattern that
                # exhausts the iGPU's SDMA queues), give up on GPU for the rest
                # of this process's lifetime, as a real GPU error does.
                return self._move_to_cpu_and_encode(data, **kwargs)

            # ACQUIRED, DISABLED, or ERROR all proceed on GPU; a GPU error
            # still falls back to CPU.
            return self._encode_on_primary(data, **kwargs)

    def embed_text(self, text: str) -> list[float]:
        """
        Generate the embedding for a single search query.

        This is the request-path embedding: it waits only briefly for the GPU
        lock and encodes on CPU for this call when the lock is busy (see
        ``_encode_with_fallback``). It is synchronous, so async callers run it
        (or the search that calls it) in a worker thread.

        Args:
            text: Text to embed

        Returns:
            List of floats representing the embedding vector
        """
        embedding = self._encode_with_fallback(text, query=True, convert_to_numpy=True)
        return embedding.tolist()

    def embed_texts(self, texts: list[str], query: bool = False) -> list[list[float]]:
        """
        Generate embeddings for multiple texts.

        Args:
            texts: List of texts to embed
            query: True for a small request-path batch, which gets the query
                lock behaviour of ``embed_text``; indexing leaves it False.

        Returns:
            List of embedding vectors
        """
        embeddings = self._encode_with_fallback(texts, query=query, convert_to_numpy=True)
        return [emb.tolist() for emb in embeddings]

    @property
    def embedding_dimension(self) -> int:
        """Return the dimension of embeddings produced by this model."""
        if self.model_name in MODEL_DIMENSIONS:
            return MODEL_DIMENSIONS[self.model_name]
        # Fallback: query the model (requires loading it)
        return self.model.get_sentence_embedding_dimension()


# Singleton instance
_embedding_service: EmbeddingService | None = None


def get_embedding_service(model_name: str = None) -> EmbeddingService:
    """
    Get or create the embedding service singleton.

    Args:
        model_name: Model to use (only used on first call, defaults to settings)

    Returns:
        EmbeddingService instance
    """
    global _embedding_service
    if _embedding_service is None:
        _embedding_service = EmbeddingService(model_name)
    return _embedding_service


def reset_embedding_service() -> None:
    """
    Reset the embedding service singleton.

    For testing only - allows tests to start with fresh state.
    WARNING: This causes model to reload on next use (~2s).
    """
    global _embedding_service
    _embedding_service = None
