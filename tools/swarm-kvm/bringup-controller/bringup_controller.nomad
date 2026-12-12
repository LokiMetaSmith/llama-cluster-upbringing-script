# Swarm KVM Bringup Controller — Parameterized Batch Job
#
# One dispatch per target machine. The controller runs the deterministic
# BIOS -> PXE -> SSH state machine, calling the local VLM only for visual
# reasoning (BIOS navigation, boot-failure diagnosis).
#
# Dispatch metadata is exposed to the task as NOMAD_META_* env vars;
# controller.py reads TARGET_ID / NOMAD_META_target_id, VLM_MODEL /
# NOMAD_META_vlm_model, and DRY_RUN / NOMAD_META_dry_run directly.
#
#   nomad run bringup_controller.nomad          # validate/register
#   nomad job dispatch \
#     -meta target_id=node-04 \
#     -meta vlm_model=llama-vlm-8b \
#     bringup-controller
#   nomad job dispatch -meta target_id=node-05 -meta dry_run=true bringup-controller
#
# Service discovery (Consul DNS, no template needed):
#   VLM_API_BASE  -> llama-vlm.service.consul:8080 (register your VLM job's
#                    service block with name "llama-vlm"; port 8080 is the
#                    Traefik API on the controller, so keep the VLM on its
#                    own host/port and point VLM_API_BASE accordingly)
#   MQTT_HOST     -> mosquitto.service.consul (ESP32 actuator broker)
#   CONSUL_HTTP_ADDR -> consul.service.consul:8500 (enables KV session locks)

job "bringup-controller" {
  datacenters = ["dc1"]
  type        = "batch"

  # One dispatch per physical target; metadata selects the target.
  parameterized {
    meta_required = ["target_id"]
    meta_optional = ["vlm_model", "dry_run"]
  }

  # A stalled bringup must never retry itself into a loop; failures exit
  # non-zero and are re-dispatched manually after review.
  meta {
    owner = "swarm-kvm"
  }

  group "bringup" {
    count = 1

    network {
      mode = "bridge"
    }

    ephemeral_disk {
      size = 100
    }

    task "controller" {
      driver = "docker"

      config {
        image = "bringup-controller:local"
      }

      resources {
        cpu    = 300
        memory = 256
      }

      env {
        # Consul service discovery (DNS).
        VLM_API_BASE          = "http://llama-vlm.service.consul:8080/v1"
        VLM_MODEL             = "llama-vlm-8b"
        MQTT_HOST             = "mosquitto.service.consul"
        MQTT_PORT             = "1883"
        CONSUL_HTTP_ADDR      = "consul.service.consul:8500"

        # Targets registry baked into the image; override for ad-hoc runs.
        SWARM_KVM_TARGETS_FILE = "/app/targets.yaml"

        # Optional: shell hook invoked after SSH handoff (e.g. register the
        # node in inventory.yaml / trigger Ansible provisioning).
        # BRINGUP_HOOK_CMD = "/local/hooks/post_handoff.sh"
      }

      logs {
        max_files     = 3
        max_file_size = 5
      }
    }
  }
}
