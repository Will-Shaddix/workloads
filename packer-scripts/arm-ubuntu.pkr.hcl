packer {
  required_plugins {
    qemu = {
      source  = "github.com/hashicorp/qemu"
      version = "~> 1"
    }
  }
}

variable "image_name" {
  type    = string
}

variable "ssh_password" {
  type    = string
  default = "12345"
}

variable "ssh_username" {
  type    = string
  default = "gem5"
}

variable "ubuntu_version" {
  type    = string
  default = "24.04"
  validation {
    condition     = contains(["22.04", "24.04"], var.ubuntu_version)
    error_message = "Ubuntu version must be either 22.04 or 24.04."
  }
}

locals {
  iso_data = {
    "22.04" = {
      iso_url       = "https://old-releases.ubuntu.com/releases/jammy/ubuntu-22.04-live-server-arm64.iso"
      iso_checksum  = "sha256:c209ab013280d3cd26a344def60b7b19fbb427de904ea285057d94ca6ac82dd5"
      output_dir    = "${var.image_name}-2204"
      http_directory = "http/arm-2204"
    }
    "24.04" = {
      iso_url       = "https://cdimage.ubuntu.com/releases/24.04/release/ubuntu-24.04.1-live-server-arm64.iso"
      iso_checksum  = "sha256:5ceecb7ef5f976e8ab3fffee7871518c8e9927ec221a3bb548ee1193989e1773"
      output_dir    = "${var.image_name}-2404"
      http_directory = "http/arm-2404"
    }
  }
}

variable "use_kvm" {
  type    = string
  default = "true"
  validation {
    condition     = contains(["true", "false"], var.use_kvm)
    error_message = "KVM option must be either 'true' or 'false'."
  }
}

locals {
  qemuargs_base = [
    ["-boot", "order=dc"],
    ["-bios", "./files/flash0.img"],
    ["-machine", "virt"],
    ["-machine", "gic-version=3"],
    ["-device", "virtio-gpu-pci"],
    ["-device", "qemu-xhci"],
    ["-device", "usb-kbd"],

    # ["-nographic"],
    # ["-serial", "mon:stdio"],
  ]

  qemuargs_net = [
    ["-netdev", "user,id=net0,hostfwd=tcp:127.0.0.1:{{ .SSHHostPort }}-:22"],
    ["-device", "virtio-net-pci,netdev=net0,mac=52:54:00:12:34:56"]
  ]

  qemuargs_kvm = concat(local.qemuargs_base,[
    ["-cpu", "host"],
    ["-enable-kvm"]
  ])

  qemuargs_no_kvm = concat(local.qemuargs_base,[
    ["-cpu", "cortex-a57"]
  ])

  qemuargs_selected = var.use_kvm == "true" ? local.qemuargs_kvm : local.qemuargs_no_kvm
  
  qemuargs          = concat(local.qemuargs_selected, local.qemuargs_net)
}

source "qemu" "initialize" {
  boot_command     = [
                      "c<wait>",
                      "linux /casper/vmlinuz autoinstall ds=nocloud-net\\;s=http://{{.HTTPIP}}:{{.HTTPPort}}/ console=ttyAMA0 --- ",
                      "<enter><wait>",
                      "initrd /casper/initrd",
                      "<enter><wait>",
                      "boot",
                      "<enter>",
                      "<wait>"
                      ]
  cpus             = "32"
  disk_size        = "64000"
  format           = "raw"
  headless         = "true"
  http_directory   = local.iso_data[var.ubuntu_version].http_directory
  iso_checksum     = local.iso_data[var.ubuntu_version].iso_checksum
  iso_urls         = [local.iso_data[var.ubuntu_version].iso_url]
  memory           = "65536"
  output_directory = local.iso_data[var.ubuntu_version].output_dir
  qemu_binary      = "/usr/bin/qemu-system-aarch64"
  qemuargs         = local.qemuargs
  shutdown_command = "echo '${var.ssh_password}'|sudo -S shutdown -P now"
  ssh_password     = "${var.ssh_password}"
  ssh_username     = "${var.ssh_username}"
  ssh_wait_timeout = "60m"
  vm_name          = "disk-image"
  ssh_handshake_attempts = "1000"
}

build {
  sources = ["source.qemu.initialize"]

  provisioner "file" {
    destination = "/home/gem5/"
    source      = "files/arm/gem5_init.sh"
  }

  provisioner "file" {
    destination = "/home/gem5/"
    source      = "files/arm/after_boot.sh"
  }

  provisioner "file" {
    destination = "/home/gem5/"
    source      = "files/serial-getty@.service-override.conf"
  }

  provisioner "file" {
    destination = "/home/gem5/"
    source      = "files/00-default.preset"
  }

  provisioner "file" {
    destination = "/home/gem5/"
    source      = "files/10-enable-essential.preset"
  }

  provisioner "file" {
    destination = "/home/gem5"
    source      = "modules/u2204/files/5.15.199" 

  }

  provisioner "file" {
    destination = "/home/gem5"
    source      = "modules/u2404/files/6.8.12"
  }

  provisioner "shell" {
    inline = [
      "mkdir -p /home/gem5/workloads",
      "mkdir -p /home/gem5/workloads/annotate",
      "mkdir -p /home/gem5/workloads/cmpi",
    ]
  }

  provisioner "file" {
    destination = "/home/gem5/workloads/annotate/"
    source      = "annotate/include"
  }

  provisioner "file" {
    destination = "/home/gem5/workloads/annotate/"
    source      = "annotate/annotate.c"
  }

  provisioner "file" {
    destination = "/home/gem5/workloads/annotate/"
    source      = "annotate/Makefile"
  }

  provisioner "file" {
    destination = "/home/gem5/workloads/annotate/"
    source      = "annotate/gem5"
  }

  provisioner "file" {
    destination = "/home/gem5/workloads/"
    source      = "mpi_bench"
  }

  provisioner "file" {
    destination = "/home/gem5/workloads/"
    source      = "branson"
  }

  provisioner "file" {
    destination = "/home/gem5/workloads/"
    source      = "hpcg"
  }

  provisioner "file" {
    destination = "/home/gem5/workloads/"
    source      = "NPB3.4-OMP"
  }

  provisioner "file" {
    destination = "/home/gem5/workloads/"
    source      = "NPB3.4-MPI"
  }

  provisioner "file" {
    destination = "/home/gem5/workloads/"
    source      = "mmap_override"
  }

  provisioner "file" {
    destination = "/home/gem5/workloads/"
    source      = "osu-micro-benchmarks-8.0b2"
  }

  provisioner "file" {
    destination = "/home/gem5/workloads/"
    source      = "simple-vector-bench"
  }

  provisioner "file" {
    destination = "/home/gem5/workloads/"
    source      = "spatter-traces"
  }

  provisioner "file" {
    destination = "/home/gem5/workloads/"
    source      = "UME"
  }

  provisioner "file" {
    destination = "/home/gem5/workloads/"
    source      = "../../ompi"
  }

  # cMPI (MPICH 4.2.3 + CXL-SHM, ported to AArch64). The trailing slash uploads
  # the tree's contents into /home/gem5/workloads/cmpi (created above);
  # install-benchmarks.sh builds it into cmpi/build-output.
  provisioner "file" {
    destination = "/home/gem5/workloads/cmpi"
    source      = "../../cMPI/mpich/"
  }

  provisioner "file" {
    destination = "/home/gem5/workloads/"
    source      = "/home/wshaddix/Research/cxl_like_coherency/workloads/graph500-graph500-3.0.0"
  }

  # OSU single-OS artifact fix: per-host-copy scripts (make_host_copies.sh,
  # per_host.sh, check_copies.sh, maps_dump.c, check_maps.py). install-benchmarks.sh
  # consumes these from /home/gem5/workloads/osu_artifact_fix/.
  provisioner "file" {
    destination = "/home/gem5/workloads/"
    source      = "osu_artifact_fix"
  }

  provisioner "shell" {
    execute_command = "echo '${var.ssh_password}' | {{ .Vars }} sudo -E -S bash '{{ .Path }}'"
    scripts         = ["scripts/install-driver.sh", "scripts/install-packages.sh"]
    environment_vars = ["ISA=arm64", "DISTRO_VERSION=${var.ubuntu_version}", "DEBIAN_FRONTEND=noninteractive"]
    expect_disconnect = true
  }

  provisioner "shell" {
    scripts = ["scripts/install-benchmarks.sh"]
  }

  provisioner "shell" {
    execute_command = "echo '${var.ssh_password}' | {{ .Vars }} sudo -E -S bash '{{ .Path }}'"
    scripts         = ["scripts/install-gem5-init.sh", "scripts/disable-services.sh"]
    expect_disconnect = true
  }
}
