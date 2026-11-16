using UnrealBuildTool;
using System.Collections.Generic;

public class __MODULE__EditorTarget : TargetRules
{
	public __MODULE__EditorTarget(TargetInfo Target) : base(Target)
	{
		Type = TargetType.Editor;
		DefaultBuildSettings = BuildSettingsVersion.V7;
		IncludeOrderVersion = EngineIncludeOrderVersion.Unreal5_8;
		ExtraModuleNames.Add("__MODULE__");
	}
}
