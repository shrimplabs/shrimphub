#pragma once

#include "CoreMinimal.h"
#include "Subsystems/GameInstanceSubsystem.h"
#include "Tickable.h"
#include "Dom/JsonObject.h"
#include "Kismet/BlueprintAsyncActionBase.h"
#include "SwarmQASubsystem.generated.h"

class FSocket;
class UWidget;
class UButton;

/**
 * Swarm QA servers for Unreal: the same JSON-over-TCP protocol as the Godot
 * StateServer / TestHarness autoloads (docs/game_test_harness_spec.md), so
 * swarm QA agents and playthrough bots drive Unreal games unchanged.
 *
 *   StateServer  127.0.0.1:11009 (-StatePort=N or STATE_PORT env)
 *   TestHarness  127.0.0.1:11010 (-HarnessPort=N), only with -TestHarness
 *
 * Inactive in Shipping builds. Everything runs on the game thread from Tick,
 * so commands see a consistent game state.
 */
UCLASS()
class SWARMQA_API USwarmQASubsystem : public UGameInstanceSubsystem, public FTickableGameObject
{
	GENERATED_BODY()

public:
	static USwarmQASubsystem* Get(const UObject* WorldContext);

	virtual void Initialize(FSubsystemCollectionBase& Collection) override;
	virtual void Deinitialize() override;

	// FTickableGameObject
	virtual void Tick(float DeltaTime) override;
	virtual TStatId GetStatId() const override;
	virtual bool IsTickable() const override { return bActive; }
	virtual bool IsTickableWhenPaused() const override { return true; }
	virtual ETickableTickType GetTickableTickType() const override { return ETickableTickType::Conditional; }

	/** Stable lookup label for a widget or actor (Godot's qa_label meta): press_button / a11y_tree match it. */
	UFUNCTION(BlueprintCallable, Category = "SwarmQA", meta = (WorldContext = "WorldContext"))
	static void SetQALabel(const UObject* WorldContext, UObject* Target, const FString& Label);

	UFUNCTION(BlueprintPure, Category = "SwarmQA", meta = (WorldContext = "WorldContext"))
	static bool IsTestHarnessEnabled(const UObject* WorldContext);

	/**
	 * TestHarness checkpoint: pause, send State to the connected controller,
	 * resume and call OnAction with its reply. Returns immediately (empty
	 * action) when the harness is off. Blueprint: SwarmQA Checkpoint node.
	 */
	void Checkpoint(TSharedRef<FJsonObject> State, TFunction<void(TSharedPtr<FJsonObject>)> OnAction);

	bool IsHarnessEnabled() const { return HarnessListen != nullptr; }

private:
	struct FConn
	{
		FSocket* Socket = nullptr;
		TArray<uint8> Buffer;
		double AcceptedAt = 0.0;
		// A reply held back until the command has played out (drag).
		double ReplyAt = 0.0;
		FString PendingReply;
	};

	struct FTimedCall
	{
		double At = 0.0;
		TFunction<void()> Fn;
	};

	// Sockets
	FSocket* OpenListener(int32 Port, const TCHAR* Name);
	void AcceptAll(FSocket* Listener, TArray<FConn>& Into);
	static bool ReadLine(FConn& Conn, FString& OutLine);
	static void SendLine(FSocket* Socket, const FString& Json);
	static void CloseSocket(FSocket*& Socket);
	static FString ToJson(const TSharedRef<FJsonObject>& Obj);
	static TSharedPtr<FJsonObject> ParseJson(const FString& Text);
	static TSharedRef<FJsonObject> Error(const FString& Message);
	static TSharedRef<FJsonObject> Ok();

	// StateServer
	void TickStateServer(double Now);
	void Dispatch(FConn& Conn, const TSharedRef<FJsonObject>& Cmd);
	TSharedRef<FJsonObject> BuildState();
	TSharedRef<FJsonObject> BuildA11yTree();
	TSharedRef<FJsonObject> Screenshot();
	TSharedRef<FJsonObject> HandleInput(const TSharedRef<FJsonObject>& Cmd);
	TSharedRef<FJsonObject> PressButton(const FString& Id);
	TSharedRef<FJsonObject> Navigation(const TSharedRef<FJsonObject>& Cmd);
	AActor* FindActorByName(const FString& Name) const;
	void QueueMacro(const TArray<TSharedPtr<FJsonValue>>& Actions);
	void TickMacro(double Now);
	void RunMacroStep(const TSharedRef<FJsonObject>& Step, double Now);

	// TestHarness
	void TickHarness(double Now);
	TSharedRef<FJsonObject> HandleNav(const TSharedRef<FJsonObject>& Cmd);

	// Game queries
	UWorld* GameWorld() const;
	FString LevelName() const;
	FString LabelFor(const UObject* Obj) const;
	FString WidgetLabel(UWidget* Widget) const;
	static FString InnerText(UWidget* Widget);
	void ForEachViewportWidget(TFunctionRef<void(UWidget*, const FString&)> Fn) const;
	TSharedRef<FJsonObject> ExportWidget(UWidget* Widget, const FString& ParentPath, int32& Budget) const;
	bool WidgetPixelBounds(UWidget* Widget, FBox2D& OutBounds) const;
	bool PixelToAbsolute(const FVector2D& Pixel, FVector2D& OutAbsolute) const;

	// Input (through Slate, so clicks are hit-tested like a real player's)
	void MouseMove(const FVector2D& Pixel);
	void MouseButton(const FVector2D& Pixel, const FKey& Button, bool bDown);
	void Click(const FVector2D& Pixel, const FKey& Button);
	void Wheel(const FVector2D& Pixel, float Delta);
	void KeyEvent(const FKey& Key, bool bDown);
	void HoldKey(const FKey& Key, double Seconds, double Now);
	static FKey ParseKey(const FString& Name);
	class UInputAction* FindInputAction(const FString& Name) const;
	class UEnhancedInputLocalPlayerSubsystem* EnhancedInput() const;
	bool FireAction(const FString& Name, double HoldSeconds, double Now);
	bool SetPersistentAction(const FString& Name, bool bPressed);

	bool bActive = false;
	FSocket* StateListen = nullptr;
	FSocket* HarnessListen = nullptr;
	TArray<FConn> StateConns;
	TArray<FConn> HarnessConns;

	TArray<TSharedPtr<FJsonObject>> MacroSteps;
	double MacroWaitUntil = 0.0;
	TArray<FTimedCall> Timers;
	FVector2D LastMousePixel = FVector2D::ZeroVector;
	bool bMenuKeyContext = false;

	TMap<TWeakObjectPtr<const UObject>, FString> QALabels;

	// Checkpoint in progress
	TSharedPtr<FJsonObject> CheckpointState;
	TFunction<void(TSharedPtr<FJsonObject>)> CheckpointCallback;
	FConn CheckpointConn;
	bool bCheckpointSent = false;
	bool bPausedByCheckpoint = false;
};

DECLARE_DYNAMIC_MULTICAST_DELEGATE_OneParam(FSwarmQAActionDelegate, const FString&, ActionJson);

/** Blueprint node: SwarmQA Checkpoint(StateJson) -> OnAction(ActionJson). */
UCLASS()
class SWARMQA_API USwarmQACheckpointAction : public UBlueprintAsyncActionBase
{
	GENERATED_BODY()

public:
	UPROPERTY(BlueprintAssignable)
	FSwarmQAActionDelegate OnAction;

	UFUNCTION(BlueprintCallable, Category = "SwarmQA", meta = (BlueprintInternalUseOnly = "true", WorldContext = "WorldContext", DisplayName = "SwarmQA Checkpoint"))
	static USwarmQACheckpointAction* SwarmQACheckpoint(UObject* WorldContext, const FString& StateJson);

	virtual void Activate() override;

private:
	TWeakObjectPtr<UObject> Context;
	FString State;
};
