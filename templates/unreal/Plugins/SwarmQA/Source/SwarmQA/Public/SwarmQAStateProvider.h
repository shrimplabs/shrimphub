#pragma once

#include "CoreMinimal.h"
#include "UObject/Interface.h"
#include "SwarmQAStateProvider.generated.h"

UINTERFACE(BlueprintType, MinimalAPI)
class USwarmQAStateProvider : public UInterface
{
	GENERATED_BODY()
};

/**
 * Implement on the GameMode, GameState, PlayerController or Pawn to expose
 * game_state to QA agents and playthrough bots (the Unreal equivalent of a
 * Godot root scene's get_game_state()). Return a JSON object string with the
 * fields a tester needs to verify game logic: score, lives, level, phase...
 */
class ISwarmQAStateProvider
{
	GENERATED_BODY()

public:
	UFUNCTION(BlueprintNativeEvent, BlueprintCallable, Category = "SwarmQA")
	FString GetQAStateJson();
};
