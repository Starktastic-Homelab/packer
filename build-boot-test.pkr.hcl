# Boots the storage template once, checks it and deletes the clone. The CI job `storage` runs it before it hands on the
# manifest, so a template that does not boot never reaches terraform.
build {
  source "source.proxmox-clone.clone" {
    name                 = "boot-test"
    clone_vm_id          = var.storage_vm_id
    vm_id                = var.boot_test_vm_id
    vm_name              = "${var.vm_name_prefix}-boot-test"
    template_description = "Boot test of the storage template; safe to delete"
  }

  # The timeout stays below the CI step's, so packer itself ends a hung test and deletes the clone.
  provisioner "shell" {
    timeout         = "10m"
    execute_command = "sudo env {{ .Vars }} bash '{{ .Path }}'"
    script          = "scripts/boot-test.sh"
  }

  # Packer deletes the clone of a red test itself. After a green one it would keep the clone as a template: artifice
  # swaps that artifact for a file (any file will do), and keep_input_artifact = false deletes the clone.
  post-processor "artifice" {
    files               = ["scripts/boot-test.sh"]
    keep_input_artifact = false
  }
}
