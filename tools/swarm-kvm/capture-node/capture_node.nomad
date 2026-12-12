job "capture-node" {
  datacenters = ["dc1"]
  type        = "service"
  priority    = 50

  group "capture" {
    count = 1

    network {
      port "http" {
        static = 8095
        to     = 8095
      }
    }

    service {
      name = "capture-node"
      port = "http"

      check {
        type     = "http"
        path     = "/health"
        interval = "10s"
        timeout  = "2s"
      }
    }

    ephemeral_disk {
      size = 100
    }

    task "capture" {
      driver = "docker"

      config {
        image = "capture-node:local"
        ports = ["http"]
        args  = ["--host", "0.0.0.0", "--port", "8095"]

        devices {
          host_path      = "/dev/video0"
          container_path = "/dev/video0"
        }
      }

      # Pin this job to the node that physically has the HDMI capture
      # dongle plugged in. Replace the hostname (or use a node meta /
      # attribute like ${attr.capture_dongle}) before deploying.
      # constraint {
      #   attribute = "${attr.unique.hostname}"
      #   value     = "capture-node-01"
      # }

      resources {
        cpu    = 200
        memory = 256
      }

      logs {
        max_files     = 3
        max_file_size = 5
      }
    }
  }
}
