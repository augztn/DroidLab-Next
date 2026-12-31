        destination = Path(backup_dir).expanduser().resolve()
        intent = {"operation": "apps.backup", "serial": serial, "package": package, "backup_dir": backup_dir}
        require_confirmation(args, "APK backup", intent)
        require_adb(serial, cancel_event=cancel)
        paths_result = run_capture([tool_path("adb"), "-s", serial, "shell", "pm", "path", package], 45, cancel)
        if paths_result.returncode:
            raise RuntimeError(f"Could not locate APK files for {package}: {paths_result.stdout[-MAX_RETAINED_OUTPUT:]}")
        remote_paths = []
        for line in paths_result.stdout.splitlines():
            value = line.strip()
            if not value.startswith("package:"):
                continue
            remote = value[len("package:"):]
            if not remote.startswith("/") or "\x00" in remote or ".." in Path(remote).parts:
                raise RuntimeError("Android returned an invalid APK path; backup was stopped.")
            if remote not in remote_paths:
                remote_paths.append(remote)
        if not remote_paths:
            raise RuntimeError(f"No installed APK paths were returned for {package}.")
        destination.mkdir(parents=True, exist_ok=True)
        package_dir = destination / package
        if package_dir.exists() or package_dir.is_symlink():
            raise FileExistsError(f"Refusing to overwrite existing APK backup: {package_dir}")
        stage_dir = Path(tempfile.mkdtemp(prefix=f".{package}.backup-", dir=destination))
        published = False
        try:
            staged_files = []
            for index, remote in enumerate(remote_paths):
                filename = "base.apk" if index == 0 else f"split_{index}.apk"
                local = stage_dir / filename
                command = [tool_path("adb"), "-s", serial, "pull", remote, str(local)]
                response(request_id, "preflight", target=serial, command=command, destructive=False)
                pulled = run_streaming(command, timeout=180, cancel_event=cancel,
                    on_line=lambda line: response(request_id, "output", stream="stdout", line=line))
                if pulled.returncode or not local.is_file() or local.stat().st_size <= 0:
                    raise RuntimeError(f"APK backup failed for {filename}: {pulled.stdout[-MAX_RETAINED_OUTPUT:]}")
                staged_files.append(filename)

            # Reserve the final path exclusively; never replace an earlier backup.
            package_dir.mkdir()
            published = True
            for filename in staged_files:
                publish_file_no_replace(stage_dir / filename, package_dir / filename)

            manifest = {"schema_version": 1, "package": package, "files": staged_files,
                        "backup_type": "apk_files_only"}
            manifest_path = package_dir / "manifest.json"
            temporary_manifest = package_dir / "manifest.json.tmp"