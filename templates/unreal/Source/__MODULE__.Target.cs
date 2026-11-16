using UnrealBuildTool;
using System.Collections.Generic;

public class __MODULE__Target : TargetRules
{
	public __MODULE__Target(TargetInfo Target) : base(Target)
	{
		Type = TargetType.Game;
		DefaultBuildSettings = BuildSettingsVersion.V7;
		IncludeOrderVersion = EngineIncludeOrderVersion.Unreal5_8;
		ExtraModuleNames.Add("__MODULE__");
	}
}
