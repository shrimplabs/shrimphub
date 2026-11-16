BEFORE COMMITTING — compile check:
- Call `unreal_build()` when your edits are complete (not after every small edit). It compiles the editor target the same way the controller's validation does. Never run Build.sh / UnrealBuildTool / UnrealEditor yourself — run_command refuses them, and builds share a queued slot.
- Fix every `error:` line it reports and call `unreal_build()` again; repeat until it succeeds. Each build may surface the next error -- that is normal. Warnings are fine.
- Only commit after the build succeeds. If unreal_build itself cannot run, say so; the controller builds again after you finish.
