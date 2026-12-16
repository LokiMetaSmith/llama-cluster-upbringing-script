import os
import ssl
import aiohttp

import json
import asyncio
import logging
import uuid
import time
from typing import Dict, Any, Optional, Tuple

from pipecatapp.mtac_telemetry import get_primary_mtac_dir

logger = logging.getLogger(__name__)


def _resolve_nomad_cli_tls() -> Tuple[Optional[str], Optional[Tuple[str, str]], bool]:
    ca_path = os.getenv("NOMAD_CACERT", "").strip() or "/etc/nomad.d/tls/ca.pem"
    cert_path = os.getenv("NOMAD_CLIENT_CERT", "").strip()
    key_path = os.getenv("NOMAD_CLIENT_KEY", "").strip()
    if not cert_path or not key_path or cert_path.endswith("/cert.pem") or key_path.endswith("/key.pem"):
        cert_path = "/etc/nomad.d/tls/cli.cert.pem"
        key_path = "/etc/nomad.d/tls/cli.key.pem"

    tls_ready = all(
        os.path.isfile(p) and os.access(p, os.R_OK)
        for p in (ca_path, cert_path, key_path)
    )
    if tls_ready:
        return ca_path, (cert_path, key_path), True
    return None, None, False


class MTACPipelineOrchestrator:
    """
    Model Training as Code Pipeline Orchestrator.
    Handles generating and dispatching Nomad jobs for model training stages.
    """
    def __init__(self):
        cluster_ip = os.getenv("CLUSTER_IP", "127.0.0.1")
        ca_path, client_cert, tls_ready = _resolve_nomad_cli_tls()
        self._nomad_ca = ca_path
        self._nomad_client_cert = client_cert
        env_addr = os.getenv("NOMAD_ADDR", "").strip().rstrip("/")
        if env_addr:
            self.nomad_addr = env_addr
        else:
            scheme = "https" if tls_ready else "http"
            self.nomad_addr = f"{scheme}://{cluster_ip}:4646"
        self.shared_mount_point = get_primary_mtac_dir()
        self._session = None

    async def close(self):
        """Closes the underlying aiohttp session."""
        if self._session:
            await self._session.close()
            self._session = None

    def _get_session(self) -> aiohttp.ClientSession:
        if not self._session:
            if self.nomad_addr.startswith("https://") and self._nomad_ca and self._nomad_client_cert:
                ssl_ctx = ssl.create_default_context(cafile=self._nomad_ca)
                ssl_ctx.load_cert_chain(
                    certfile=self._nomad_client_cert[0],
                    keyfile=self._nomad_client_cert[1],
                )
                connector = aiohttp.TCPConnector(ssl=ssl_ctx)
                self._session = aiohttp.ClientSession(connector=connector)
            else:
                self._session = aiohttp.ClientSession()
        return self._session

    def _generate_job_def(self, stage: str, job_id: str, config: Dict[str, Any]) -> Dict[str, Any]:
        """
        Generates a Nomad job definition for a given stage, supporting both mock and real ML container backends.
        """
        backend = config.get("backend", "mock").lower()
        shared_mount_point = self.shared_mount_point

        if backend == "mock":
            driver = "docker"
            driver_config = {
                "image": "alpine:latest",
                "command": "/bin/sh",
                "args": [
                    "-c",
                    f"echo \"Starting mock {stage} with config:\"; printenv CONFIG_JSON; sleep 5; echo \"Finished mock {stage}\""
                ]
            }
        else:
            driver = "docker"
            # Default images for the backends, can be overridden by config
            image = config.get("image")
            if not image:
                if backend == "unsloth":
                    image = "unsloth/unsloth:latest"
                elif backend == "torchtune":
                    image = "pytorch/torchtune:latest"
                else:
                    # Fallback generic python ML container
                    image = "pytorch/pytorch:latest"

            # Inject script template if backend supports it
            templates = []
            script_path = None

            if backend == "unsloth" and stage == "sft":
                script_path = os.path.join(os.path.dirname(__file__), "mtac", "unsloth_sft.py")
            elif backend == "torchtune" and stage == "sft":
                script_path = os.path.join(os.path.dirname(__file__), "mtac", "torchtune_sft.py")
            elif stage == "eval":
                script_path = os.path.join(os.path.dirname(__file__), "mtac", "eval_sft.py")

            if script_path and os.path.exists(script_path):
                with open(script_path, "r") as f:
                    script_content = f.read()

                templates.append({
                    "DestPath": "local/train.py",
                    "EmbeddedTmpl": script_content,
                    "Envvars": False
                })

                # Override command to run the injected script if none provided
                if "command" not in config:
                    config["command"] = "python3"
                if "args" not in config:
                    config["args"] = ["/local/train.py"]

            driver_config = {
                "image": image,
                "command": config.get("command", "python3"),
                "args": config.get("args", ["-c", f"print('Running {stage} with {backend} backend')"]),
                "volumes": [
                    f"{shared_mount_point}:/workspace"
                ],
                "work_dir": "/workspace"
            }

            # Optional GPU support
            if config.get("use_gpu", False):
                # Request a generic GPU device mapping in Docker driver config
                # In modern Nomad/Docker, we map devices or use nvidia runtime.
                # Adding standard device mapping config to expose GPUs:
                driver_config["gpus"] = "all" # Note: requires nomad nvidia plugin or docker runtime config

        job = {
            "Job": {
                "ID": job_id,
                "Name": f"mtac-{stage}-{job_id.split('-')[-1][:8]}",
                "Type": "batch",
                "Datacenters": ["dc1"],
                "TaskGroups": [
                    {
                        "Name": "trainer",
                        "Tasks": [
                            {
                                "Name": f"{stage}-task",
                                "Driver": driver,
                                "Config": driver_config,
                                "Templates": templates if backend != "mock" else [],
                                "Env": {
                                    "CONFIG_JSON": json.dumps(config),
                                    "MTAC_JOB_ID": job_id
                                },
                                "Resources": {
                                    "CPU": config.get("cpu", 1000),
                                    "MemoryMB": config.get("memory_mb", 4096)
                                }
                            }
                        ],
                        "RestartPolicy": {
                            "Attempts": config.get("restart_attempts", 0),
                            "Mode": "fail"
                        }
                    }
                ]
            }
        }
        return job

    async def _dispatch_job(self, job_def: Dict[str, Any]) -> str:
        """
        Submits the job definition to Nomad and returns the eval ID.
        """
        url = f"{self.nomad_addr}/v1/jobs"
        session = self._get_session()
        try:
            async with session.post(url, json=job_def, timeout=10.0) as response:
                response.raise_for_status()
                data = await response.json()
                return data.get("EvalID", "")
        except aiohttp.ClientError as e:
            logger.error(f"Request failed: {e}")
            raise

    async def _wait_for_job_completion(self, job_id: str, timeout: int = 300) -> bool:
        """
        Polls the Nomad API until the batch job is dead/complete.
        Returns True if successful, False if failed or timeout.
        """
        url = f"{self.nomad_addr}/v1/job/{job_id}/allocations"
        start_time = time.time()
        session = self._get_session()

        while time.time() - start_time < timeout:
            try:
                async with session.get(url, timeout=5.0) as response:
                    if response.status == 200:
                        allocs = await response.json()
                        if not allocs:
                            await asyncio.sleep(2)
                            continue

                        # Check the latest allocation
                        alloc = allocs[0]
                        client_status = alloc.get("ClientStatus")
                        if client_status in ["complete", "failed", "lost"]:
                            logger.info(f"Job {job_id} reached terminal state: {client_status}")
                            return client_status == "complete"
            except Exception as e:
                logger.warning(f"Error polling Nomad API for job {job_id}: {e}")

            await asyncio.sleep(2)

        logger.error(f"Timeout waiting for job {job_id} to complete")
        return False

    async def run_stage(self, stage: str, config: Dict[str, Any]) -> Dict[str, Any]:
        """
        Runs a specific training pipeline stage.
        """
        job_id = f"mtac-{stage}-{str(uuid.uuid4())}"
        job_def = self._generate_job_def(stage, job_id, config)

        logger.info(f"Dispatching MTaC stage: {stage} with Job ID: {job_id}")

        try:
            await self._dispatch_job(job_def)
            success = await self._wait_for_job_completion(job_id)

            result: Dict[str, Any] = {
                "stage": stage,
                "job_id": job_id,
                "status": "success" if success else "failed",
                "message": f"Stage {stage} {'completed successfully' if success else 'failed or timed out'}."
            }

            # Read telemetry from shared workspace
            metrics_file = os.path.join(self.shared_mount_point, job_id, "metrics.jsonl")
            if os.path.exists(metrics_file):
                telemetry = []
                try:
                    with open(metrics_file, "r") as f:
                        for line in f:
                            if line.strip():
                                telemetry.append(json.loads(line))
                    result["telemetry"] = telemetry
                except Exception as parse_e:
                    logger.warning(f"Failed to parse telemetry file {metrics_file}: {parse_e}")

            return result

        except Exception as e:
            logger.error(f"Failed to dispatch or monitor job {job_id}: {e}")
            return {
                "stage": stage,
                "job_id": job_id,
                "status": "error",
                "message": str(e)
            }

    async def run_full_pipeline(self, pipeline_config: Dict[str, Any]) -> Dict[str, Any]:
        """
        Orchestrates an end-to-end pipeline (SFT -> RL -> Eval).
        """
        results = {}

        # SFT Stage
        sft_config = pipeline_config.get("sft", {})
        sft_result = await self.run_stage("sft", sft_config)
        results["sft"] = sft_result
        if sft_result["status"] != "success":
            return {"status": "failed", "stage_results": results}

        # RL Stage
        rl_config = pipeline_config.get("rl", {})
        rl_result = await self.run_stage("rl", rl_config)
        results["rl"] = rl_result
        if rl_result["status"] != "success":
            return {"status": "failed", "stage_results": results}

        # Eval Stage
        eval_config = pipeline_config.get("eval", {})
        # If we just trained a model in the SFT stage, pass that path to eval
        if sft_result["status"] == "success":
            sft_job_id = sft_result["job_id"]
            if "model" not in eval_config:
                eval_config["model"] = f"/workspace/{sft_job_id}/outputs"

        eval_result = await self.run_stage("eval", eval_config)
        results["eval"] = eval_result

        overall_status = "success" if eval_result["status"] == "success" else "failed"
        return {"status": overall_status, "stage_results": results}
