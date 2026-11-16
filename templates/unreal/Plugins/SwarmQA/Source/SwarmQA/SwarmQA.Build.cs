using UnrealBuildTool;

public class SwarmQA : ModuleRules
{
	public SwarmQA(ReadOnlyTargetRules Target) : base(Target)
	{
		PCHUsage = PCHUsageMode.UseExplicitOrSharedPCHs;

		PublicDependencyModuleNames.AddRange(new string[] { "Core", "CoreUObject", "Engine", "Json" });

		PrivateDependencyModuleNames.AddRange(new string[] {
			"Sockets", "Networking", "Slate", "SlateCore", "UMG", "InputCore",
			"EnhancedInput", "ImageWrapper", "NavigationSystem", "AIModule"
		});
	}
}
