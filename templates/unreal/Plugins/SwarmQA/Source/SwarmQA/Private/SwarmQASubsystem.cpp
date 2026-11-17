#include "SwarmQASubsystem.h"
#include "SwarmQAStateProvider.h"

#include "AIController.h"
#include "Blueprint/UserWidget.h"
#include "Blueprint/WidgetBlueprintLibrary.h"
#include "Blueprint/WidgetTree.h"
#include "Components/Button.h"
#include "Components/CheckBox.h"
#include "Components/ComboBoxString.h"
#include "Components/EditableText.h"
#include "Components/EditableTextBox.h"
#include "Components/ListView.h"
#include "Components/MultiLineEditableTextBox.h"
#include "Components/PanelWidget.h"
#include "Components/ProgressBar.h"
#include "Components/RichTextBlock.h"
#include "Components/Slider.h"
#include "Components/SpinBox.h"
#include "Components/TextBlock.h"
#include "Engine/GameInstance.h"
#include "Engine/GameViewportClient.h"
#include "Engine/LocalPlayer.h"
#include "Engine/World.h"
#include "EngineUtils.h"
#include "EnhancedInputSubsystems.h"
#include "Framework/Application/SlateApplication.h"
#include "GameFramework/GameModeBase.h"
#include "GameFramework/GameStateBase.h"
#include "GameFramework/Pawn.h"
#include "GameFramework/PlayerController.h"
#include "IImageWrapper.h"
#include "ImageUtils.h"
#include "IImageWrapperModule.h"
#include "InputAction.h"
#include "InputCoreTypes.h"
#include "Interfaces/IPv4/IPv4Address.h"
#include "Kismet/GameplayStatics.h"
#include "Misc/Base64.h"
#include "Misc/CommandLine.h"
#include "Misc/Parse.h"
#include "Modules/ModuleManager.h"
#include "NavigationPath.h"
#include "NavigationSystem.h"
#include "NavMesh/RecastNavMesh.h"
#include "Navigation/PathFollowingComponent.h"
#include "Serialization/JsonReader.h"
#include "Serialization/JsonSerializer.h"
#include "Serialization/JsonWriter.h"
#include "Sockets.h"
#include "SocketSubsystem.h"
#include "UObject/UObjectIterator.h"
#include "UnrealClient.h"
#include "Widgets/SViewport.h"

DEFINE_LOG_CATEGORY_STATIC(LogSwarmQA, Log, All);

namespace SwarmQA
{
	constexpr int32 DefaultStatePort = 11009;
	constexpr int32 DefaultHarnessPort = 11010;
	// Old clients connect and read without sending. A client that does send gets
	// this long for its command to arrive (a loaded machine or an ssh tunnel can
	// take more than a frame or two); answering sooner drops the command.
	constexpr double BareConnectStateAfter = 1.0;
	constexpr double NavCommandWait = 1.0;
	constexpr double ConnTimeout = 10.0;
	constexpr int32 MaxActors = 300;
	constexpr int32 MaxWidgets = 400;

	// Sent with input replies while the TestHarness holds the game at a checkpoint.
	const TCHAR* const CheckpointInputNote = TEXT("The game is paused at a TestHarness checkpoint, waiting for harness_step. A paused game does not run key, action or axis input (only bindings marked to run when paused, and UI buttons), so this input was most likely dropped. Release the checkpoint with harness_step, then send the input again. This is the harness waiting, not a bug in the game.");
	const TCHAR* const CheckpointPressNote = TEXT("The button's click handler was fired, but the game is paused at a TestHarness checkpoint: nothing advances until harness_step releases it. Check the result after harness_step.");

	/** Marks an ok reply as sent while the game sits at a checkpoint. */
	void NoteCheckpoint(const TSharedRef<FJsonObject>& Reply, const TCHAR* Note)
	{
		if (!Reply->HasField(TEXT("ok")))
		{
			return;
		}
		FString Existing;
		Reply->TryGetStringField(TEXT("note"), Existing);
		Reply->SetBoolField(TEXT("in_checkpoint"), true);
		Reply->SetStringField(TEXT("note"), Existing.IsEmpty() ? FString(Note) : Existing + TEXT(" ") + Note);
	}

	int32 PortFromCommandLine(const TCHAR* Switch, const TCHAR* Alt, const TCHAR* Env, int32 Default)
	{
		int32 Port = 0;
		if (FParse::Value(FCommandLine::Get(), Switch, Port) || FParse::Value(FCommandLine::Get(), Alt, Port))
		{
			return Port;
		}
		if (Env)
		{
			const FString FromEnv = FPlatformMisc::GetEnvironmentVariable(Env);
			if (!FromEnv.IsEmpty())
			{
				return FCString::Atoi(*FromEnv);
			}
		}
		return Default;
	}

	TArray<TSharedPtr<FJsonValue>> Vec(std::initializer_list<double> Values)
	{
		TArray<TSharedPtr<FJsonValue>> Out;
		for (double V : Values)
		{
			Out.Add(MakeShared<FJsonValueNumber>(V));
		}
		return Out;
	}

	double Num(const TSharedRef<FJsonObject>& Obj, const TCHAR* Field, double Default)
	{
		double V = Default;
		Obj->TryGetNumberField(Field, V);
		return V;
	}

	FString Str(const TSharedRef<FJsonObject>& Obj, const TCHAR* Field, const FString& Default = FString())
	{
		FString V;
		return Obj->TryGetStringField(Field, V) ? V : Default;
	}

	constexpr int32 MaxNavAgents = 64;
	constexpr int32 MaxPathPoints = 64;

	TArray<TSharedPtr<FJsonValue>> VecOf(const FVector& V)
	{
		return Vec({ V.X, V.Y, V.Z });
	}

	bool ReadVec(const TSharedPtr<FJsonValue>& Value, FVector& Out)
	{
		const TArray<TSharedPtr<FJsonValue>>* Arr = nullptr;
		if (!Value.IsValid() || !Value->TryGetArray(Arr) || Arr->Num() < 3)
		{
			return false;
		}
		Out = FVector((*Arr)[0]->AsNumber(), (*Arr)[1]->AsNumber(), (*Arr)[2]->AsNumber());
		return true;
	}

	const TCHAR* MoveStatusName(EPathFollowingStatus::Type Status)
	{
		switch (Status)
		{
		case EPathFollowingStatus::Idle: return TEXT("idle");
		case EPathFollowingStatus::Waiting: return TEXT("waiting");
		case EPathFollowingStatus::Paused: return TEXT("paused");
		case EPathFollowingStatus::Moving: return TEXT("moving");
		default: return TEXT("unknown");
		}
	}

	const TCHAR* RuntimeGenerationName(ERuntimeGenerationType Type)
	{
		switch (Type)
		{
		case ERuntimeGenerationType::Static: return TEXT("static");
		case ERuntimeGenerationType::DynamicModifiersOnly: return TEXT("dynamic_modifiers_only");
		case ERuntimeGenerationType::Dynamic: return TEXT("dynamic");
		default: return TEXT("legacy");
		}
	}
}

// ---------------------------------------------------------------------------
// Lifecycle
// ---------------------------------------------------------------------------

USwarmQASubsystem* USwarmQASubsystem::Get(const UObject* WorldContext)
{
	const UWorld* World = GEngine ? GEngine->GetWorldFromContextObject(WorldContext, EGetWorldErrorMode::ReturnNull) : nullptr;
	UGameInstance* GI = World ? World->GetGameInstance() : nullptr;
	return GI ? GI->GetSubsystem<USwarmQASubsystem>() : nullptr;
}

void USwarmQASubsystem::Initialize(FSubsystemCollectionBase& Collection)
{
	Super::Initialize(Collection);
#if UE_BUILD_SHIPPING
	// Shipping builds never expose a control port: it reads game state and injects input.
	return;
#else
	if (IsRunningCommandlet() || IsRunningDedicatedServer())
	{
		return;
	}
	const int32 StatePort = SwarmQA::PortFromCommandLine(TEXT("StatePort="), TEXT("state-port="), TEXT("STATE_PORT"), SwarmQA::DefaultStatePort);
	StateListen = OpenListener(StatePort, TEXT("SwarmQA StateServer"));
	if (FParse::Param(FCommandLine::Get(), TEXT("TestHarness")) || FParse::Param(FCommandLine::Get(), TEXT("test-harness")))
	{
		const int32 HarnessPort = SwarmQA::PortFromCommandLine(TEXT("HarnessPort="), TEXT("harness-port="), nullptr, SwarmQA::DefaultHarnessPort);
		HarnessListen = OpenListener(HarnessPort, TEXT("SwarmQA TestHarness"));
	}
	bActive = StateListen != nullptr || HarnessListen != nullptr;
#endif
}

void USwarmQASubsystem::Deinitialize()
{
	for (FConn& C : StateConns) { CloseSocket(C.Socket); }
	for (FConn& C : HarnessConns) { CloseSocket(C.Socket); }
	StateConns.Reset();
	HarnessConns.Reset();
	CloseSocket(CheckpointConn.Socket);
	CloseSocket(StateListen);
	CloseSocket(HarnessListen);
	bActive = false;
	Super::Deinitialize();
}

TStatId USwarmQASubsystem::GetStatId() const
{
	RETURN_QUICK_DECLARE_CYCLE_STAT(USwarmQASubsystem, STATGROUP_Tickables);
}

void USwarmQASubsystem::Tick(float DeltaTime)
{
	const double Now = FPlatformTime::Seconds();
	// Calls that came due in the same frame (a hitch) run in the order they were
	// timed for: a drag's moves before its release, never the release first.
	TArray<FTimedCall> Due;
	for (int32 i = Timers.Num() - 1; i >= 0; --i)
	{
		if (Now >= Timers[i].At)
		{
			Due.Add(MoveTemp(Timers[i]));
			Timers.RemoveAtSwap(i);
		}
	}
	Due.StableSort([](const FTimedCall& A, const FTimedCall& B) { return A.At < B.At; });
	for (FTimedCall& Call : Due)
	{
		Call.Fn();
	}
	TickMacro(Now);
	TickStateServer(Now);
	TickHarness(Now);
}

// ---------------------------------------------------------------------------
// Sockets
// ---------------------------------------------------------------------------

FSocket* USwarmQASubsystem::OpenListener(int32 Port, const TCHAR* Name)
{
	ISocketSubsystem* SS = ISocketSubsystem::Get(PLATFORM_SOCKETSUBSYSTEM);
	if (!SS)
	{
		return nullptr;
	}
	FSocket* Socket = SS->CreateSocket(NAME_Stream, Name, false);
	if (!Socket)
	{
		return nullptr;
	}
	TSharedRef<FInternetAddr> Addr = SS->CreateInternetAddr();
	Addr->SetIp(FIPv4Address(127, 0, 0, 1).Value);
	Addr->SetPort(Port);
	Socket->SetReuseAddr(true);
	Socket->SetNonBlocking(true);
	if (!Socket->Bind(*Addr) || !Socket->Listen(16))
	{
		UE_LOG(LogSwarmQA, Warning, TEXT("%s: could not bind 127.0.0.1:%d -- QA unavailable"), Name, Port);
		SS->DestroySocket(Socket);
		return nullptr;
	}
	UE_LOG(LogSwarmQA, Display, TEXT("%s: listening on port %d"), Name, Port);
	return Socket;
}

void USwarmQASubsystem::AcceptAll(FSocket* Listener, TArray<FConn>& Into)
{
	bool bPending = false;
	while (Listener && Listener->HasPendingConnection(bPending) && bPending)
	{
		FSocket* Client = Listener->Accept(TEXT("SwarmQA client"));
		if (!Client)
		{
			break;
		}
		Client->SetNonBlocking(true);
		Client->SetNoDelay(true);
		FConn Conn;
		Conn.Socket = Client;
		Conn.AcceptedAt = FPlatformTime::Seconds();
		Into.Add(MoveTemp(Conn));
	}
}

bool USwarmQASubsystem::ReadLine(FConn& Conn, FString& OutLine)
{
	uint32 Pending = 0;
	while (Conn.Socket && Conn.Socket->HasPendingData(Pending) && Pending > 0)
	{
		const int32 Start = Conn.Buffer.Num();
		Conn.Buffer.AddUninitialized(FMath::Min<uint32>(Pending, 65536));
		int32 Read = 0;
		Conn.Socket->Recv(Conn.Buffer.GetData() + Start, Conn.Buffer.Num() - Start, Read);
		Conn.Buffer.SetNum(Start + FMath::Max(Read, 0));
		if (Read <= 0)
		{
			break;
		}
	}
	const int32 Newline = Conn.Buffer.Find(static_cast<uint8>('\n'));
	if (Newline == INDEX_NONE)
	{
		return false;
	}
	const FUTF8ToTCHAR Text(reinterpret_cast<const ANSICHAR*>(Conn.Buffer.GetData()), Newline);
	OutLine = FString(Text.Length(), Text.Get()).TrimStartAndEnd();
	return true;
}

void USwarmQASubsystem::SendLine(FSocket* Socket, const FString& Json)
{
	if (!Socket)
	{
		return;
	}
	const FTCHARToUTF8 Utf8(*(Json + TEXT("\n")));
	Socket->SetNonBlocking(false); // screenshots are large; let the kernel drain them
	int32 Offset = 0;
	while (Offset < Utf8.Length())
	{
		int32 Sent = 0;
		if (!Socket->Send(reinterpret_cast<const uint8*>(Utf8.Get()) + Offset, Utf8.Length() - Offset, Sent) || Sent <= 0)
		{
			break;
		}
		Offset += Sent;
	}
	Socket->SetNonBlocking(true);
}

void USwarmQASubsystem::CloseSocket(FSocket*& Socket)
{
	if (Socket)
	{
		Socket->Close();
		ISocketSubsystem::Get(PLATFORM_SOCKETSUBSYSTEM)->DestroySocket(Socket);
		Socket = nullptr;
	}
}

FString USwarmQASubsystem::ToJson(const TSharedRef<FJsonObject>& Obj)
{
	FString Out;
	const TSharedRef<TJsonWriter<TCHAR, TCondensedJsonPrintPolicy<TCHAR>>> Writer =
		TJsonWriterFactory<TCHAR, TCondensedJsonPrintPolicy<TCHAR>>::Create(&Out);
	FJsonSerializer::Serialize(Obj, Writer);
	return Out;
}

TSharedPtr<FJsonObject> USwarmQASubsystem::ParseJson(const FString& Text)
{
	TSharedPtr<FJsonObject> Obj;
	const TSharedRef<TJsonReader<>> Reader = TJsonReaderFactory<>::Create(Text);
	if (!FJsonSerializer::Deserialize(Reader, Obj))
	{
		return nullptr;
	}
	return Obj;
}

TSharedRef<FJsonObject> USwarmQASubsystem::Error(const FString& Message)
{
	TSharedRef<FJsonObject> Obj = MakeShared<FJsonObject>();
	Obj->SetStringField(TEXT("error"), Message);
	return Obj;
}

TSharedRef<FJsonObject> USwarmQASubsystem::Ok()
{
	TSharedRef<FJsonObject> Obj = MakeShared<FJsonObject>();
	Obj->SetBoolField(TEXT("ok"), true);
	return Obj;
}

// ---------------------------------------------------------------------------
// StateServer
// ---------------------------------------------------------------------------

void USwarmQASubsystem::TickStateServer(double Now)
{
	AcceptAll(StateListen, StateConns);
	for (int32 i = StateConns.Num() - 1; i >= 0; --i)
	{
		FConn& Conn = StateConns[i];
		FString Line;
		bool bDone = false;
		if (Conn.ReplyAt > 0.0)
		{
			if (Now >= Conn.ReplyAt)
			{
				SendLine(Conn.Socket, Conn.PendingReply);
				bDone = true;
			}
		}
		else if (ReadLine(Conn, Line))
		{
			TSharedPtr<FJsonObject> Cmd = Line.StartsWith(TEXT("{")) ? ParseJson(Line) : nullptr;
			if (!Cmd.IsValid())
			{
				Cmd = MakeShared<FJsonObject>();
				Cmd->SetStringField(TEXT("command"), Line);
			}
			Dispatch(Conn, Cmd.ToSharedRef());
			bDone = Conn.ReplyAt <= 0.0;
		}
		else if (Conn.Buffer.Num() == 0 && Now - Conn.AcceptedAt > SwarmQA::BareConnectStateAfter)
		{
			SendLine(Conn.Socket, ToJson(BuildState())); // bare connect: send state (Godot compat)
			bDone = true;
		}
		else if (Now - Conn.AcceptedAt > SwarmQA::ConnTimeout)
		{
			bDone = true;
		}
		if (bDone)
		{
			CloseSocket(Conn.Socket);
			StateConns.RemoveAtSwap(i);
		}
	}
}

void USwarmQASubsystem::Dispatch(FConn& Conn, const TSharedRef<FJsonObject>& Cmd)
{
	const FString Command = SwarmQA::Str(Cmd, TEXT("command"), TEXT("state"));
	const double Now = FPlatformTime::Seconds();
	TSharedRef<FJsonObject> Reply = Ok();

	if (Command == TEXT("state"))
	{
		Reply = BuildState();
	}
	else if (Command == TEXT("screenshot_b64") || Command == TEXT("screenshot_base64"))
	{
		Reply = Screenshot();
	}
	else if (Command == TEXT("a11y_tree"))
	{
		Reply = BuildA11yTree();
	}
	else if (Command == TEXT("input"))
	{
		Reply = HandleInput(Cmd);
		if (CheckpointCallback)
		{
			// The event was sent, but a paused game does not hand it to gameplay
			// code. A bare ok here reads as "the game ignored my key press".
			SwarmQA::NoteCheckpoint(Reply, SwarmQA::CheckpointInputNote);
		}
	}
	else if (Command == TEXT("press_button"))
	{
		Reply = PressButton(SwarmQA::Str(Cmd, TEXT("id")));
		if (CheckpointCallback)
		{
			SwarmQA::NoteCheckpoint(Reply, SwarmQA::CheckpointPressNote);
		}
	}
	else if (Command == TEXT("navigation"))
	{
		Reply = Navigation(Cmd);
	}
	else if (Command == TEXT("play_macro"))
	{
		const TArray<TSharedPtr<FJsonValue>>* Actions = nullptr;
		if (Cmd->TryGetArrayField(TEXT("actions"), Actions))
		{
			QueueMacro(*Actions);
		}
		if (CheckpointCallback)
		{
			SwarmQA::NoteCheckpoint(Reply, SwarmQA::CheckpointInputNote);
		}
	}
	else if (Command == TEXT("set_time_scale"))
	{
		if (UWorld* World = GameWorld())
		{
			const double Scale = FMath::Clamp(SwarmQA::Num(Cmd, TEXT("scale"), 1.0), 0.01, 20.0);
			UGameplayStatics::SetGlobalTimeDilation(World, Scale);
			Reply->SetNumberField(TEXT("time_scale"), Scale);
		}
	}
	else if (Command == TEXT("persistent_press") || Command == TEXT("persistent_release"))
	{
		const FString Action = SwarmQA::Str(Cmd, TEXT("action"));
		if (!SetPersistentAction(Action, Command == TEXT("persistent_press")))
		{
			Reply = Error(FString::Printf(TEXT("input action not found: %s"), *Action));
		}
	}
	else
	{
		Reply = Error(FString::Printf(TEXT("unknown command: %s"), *Command));
	}
	if (Command == TEXT("input") && SwarmQA::Str(Cmd, TEXT("type")) == TEXT("drag") && Reply->HasField(TEXT("ok")))
	{
		// A drag plays out over its duration. Answer once the button is released,
		// so a state read straight after the reply sees the finished drag.
		Conn.PendingReply = ToJson(Reply);
		Conn.ReplyAt = Now + FMath::Max(SwarmQA::Num(Cmd, TEXT("duration"), 0.3), 0.02) + 0.03;
		return;
	}
	SendLine(Conn.Socket, ToJson(Reply));
}

AActor* USwarmQASubsystem::FindActorByName(const FString& Name) const
{
	UWorld* World = GameWorld();
	if (!World || Name.IsEmpty())
	{
		return nullptr;
	}
	for (TActorIterator<AActor> It(World); It; ++It)
	{
		if (It->GetName() == Name || It->GetActorNameOrLabel() == Name || LabelFor(*It) == Name)
		{
			return *It;
		}
	}
	return nullptr;
}

// {"command":"navigation"} -- read-only navigation diagnostics for the live
// game world: what the editor's "show navigation" / Gameplay Debugger show a
// human, as JSON. Optional fields:
//   "project": [[x,y,z], ...]  project points onto the navmesh ("extent": [x,y,z])
//   "path": {"from": [x,y,z] | "<actor>", "to": [x,y,z] | "<actor>"}
// Always returns the nav system, nav data (with active tile counts), nav
// bounds, every AI-controlled pawn's move status, and "problems": plain-
// language findings such as an empty navmesh or an AI that is not moving.
TSharedRef<FJsonObject> USwarmQASubsystem::Navigation(const TSharedRef<FJsonObject>& Cmd)
{
	UWorld* World = GameWorld();
	if (!World)
	{
		return Error(TEXT("no game world"));
	}
	TSharedRef<FJsonObject> Reply = Ok();
	TArray<TSharedPtr<FJsonValue>> Problems;
	auto Problem = [&Problems](const FString& Text) { Problems.Add(MakeShared<FJsonValueString>(Text)); };

	UNavigationSystemV1* NavSys = FNavigationSystem::GetCurrent<UNavigationSystemV1>(World);
	Reply->SetBoolField(TEXT("navigation_system"), NavSys != nullptr);
	if (!NavSys)
	{
		Problem(TEXT("no navigation system in this world (WorldSettings navigation_system_config, or the NavigationSystem module is not loaded)"));
		Reply->SetArrayField(TEXT("problems"), Problems);
		return Reply;
	}
	Reply->SetBoolField(TEXT("build_in_progress"), NavSys->IsNavigationBuildInProgress());
	Reply->SetBoolField(TEXT("dirty_areas_queued"), NavSys->HasDirtyAreasQueued());

	TArray<TSharedPtr<FJsonValue>> Bounds;
	for (const FNavigationBounds& B : NavSys->GetNavigationBounds())
	{
		TSharedRef<FJsonObject> O = MakeShared<FJsonObject>();
		O->SetArrayField(TEXT("min"), SwarmQA::VecOf(B.AreaBox.Min));
		O->SetArrayField(TEXT("max"), SwarmQA::VecOf(B.AreaBox.Max));
		Bounds.Add(MakeShared<FJsonValueObject>(O));
	}
	Reply->SetArrayField(TEXT("bounds"), Bounds);
	if (Bounds.Num() == 0)
	{
		Problem(TEXT("no navigation bounds registered: the level needs a NavMeshBoundsVolume covering the walkable area"));
	}

	const ANavigationData* MainNav = NavSys->GetDefaultNavDataInstance();
	TArray<TSharedPtr<FJsonValue>> NavData;
	for (const ANavigationData* Data : NavSys->NavDataSet)
	{
		if (!Data)
		{
			continue;
		}
		TSharedRef<FJsonObject> O = MakeShared<FJsonObject>();
		O->SetStringField(TEXT("name"), Data->GetName());
		O->SetStringField(TEXT("type"), Data->GetClass()->GetName());
		O->SetBoolField(TEXT("default"), Data == MainNav);
		O->SetStringField(TEXT("runtime_generation"), SwarmQA::RuntimeGenerationName(Data->GetRuntimeGenerationMode()));
		if (const ARecastNavMesh* Recast = Cast<ARecastNavMesh>(Data))
		{
			const int32 Active = Recast->GetNumActiveTiles();
			O->SetNumberField(TEXT("active_tiles"), Active);
			O->SetNumberField(TEXT("agent_radius"), Data->GetConfig().AgentRadius);
			O->SetNumberField(TEXT("agent_height"), Data->GetConfig().AgentHeight);
			if (Active == 0 && !NavSys->IsNavigationBuildInProgress())
			{
				Problem(FString::Printf(TEXT("%s has 0 active tiles: the navmesh is empty, so every MoveTo fails. A game world keeps nav data loaded from the map as-is (only the editor rebuilds it on load); build it at runtime (e.g. NavSys->OnNavigationBoundsUpdated(Volume) on BeginPlay) or save the map with a built navmesh."), *Data->GetName()));
			}
		}
		NavData.Add(MakeShared<FJsonValueObject>(O));
	}
	Reply->SetArrayField(TEXT("nav_data"), NavData);
	if (NavData.Num() == 0)
	{
		Problem(TEXT("no navigation data (RecastNavMesh) in this world"));
	}

	FVector Extent(100.0, 100.0, 250.0);
	SwarmQA::ReadVec(Cmd->TryGetField(TEXT("extent")), Extent);
	auto Project = [&](const FVector& Point) -> TSharedRef<FJsonObject>
	{
		TSharedRef<FJsonObject> O = MakeShared<FJsonObject>();
		O->SetArrayField(TEXT("point"), SwarmQA::VecOf(Point));
		FNavLocation Loc;
		const bool bOn = NavSys->ProjectPointToNavigation(Point, Loc, Extent);
		O->SetBoolField(TEXT("on_navmesh"), bOn);
		if (bOn)
		{
			O->SetArrayField(TEXT("location"), SwarmQA::VecOf(Loc.Location));
			O->SetNumberField(TEXT("distance"), FVector::Dist(Point, Loc.Location));
		}
		return O;
	};

	const TArray<TSharedPtr<FJsonValue>>* ProjectArr = nullptr;
	if (Cmd->TryGetArrayField(TEXT("project"), ProjectArr))
	{
		TArray<TSharedPtr<FJsonValue>> Out;
		for (const TSharedPtr<FJsonValue>& V : *ProjectArr)
		{
			FVector P;
			if (SwarmQA::ReadVec(V, P))
			{
				Out.Add(MakeShared<FJsonValueObject>(Project(P)));
			}
		}
		Reply->SetArrayField(TEXT("projections"), Out);
	}

	const TSharedPtr<FJsonObject>* PathReq = nullptr;
	if (Cmd->TryGetObjectField(TEXT("path"), PathReq))
	{
		auto Resolve = [&](const TCHAR* Field, FVector& Out, FString& Err) -> bool
		{
			const TSharedPtr<FJsonValue> V = (*PathReq)->TryGetField(Field);
			if (SwarmQA::ReadVec(V, Out))
			{
				return true;
			}
			FString Name;
			if (V.IsValid() && V->TryGetString(Name))
			{
				if (const AActor* A = FindActorByName(Name))
				{
					Out = A->GetActorLocation();
					return true;
				}
				Err = FString::Printf(TEXT("path.%s: no actor named '%s'"), Field, *Name);
				return false;
			}
			Err = FString::Printf(TEXT("path.%s must be [x,y,z] or an actor name"), Field);
			return false;
		};
		FVector From, To;
		FString Err;
		TSharedRef<FJsonObject> O = MakeShared<FJsonObject>();
		if (Resolve(TEXT("from"), From, Err) && Resolve(TEXT("to"), To, Err))
		{
			O->SetArrayField(TEXT("from"), SwarmQA::VecOf(From));
			O->SetArrayField(TEXT("to"), SwarmQA::VecOf(To));
			const UNavigationPath* NavPath = UNavigationSystemV1::FindPathToLocationSynchronously(World, From, To);
			const bool bValid = NavPath && NavPath->IsValid();
			O->SetBoolField(TEXT("valid"), bValid);
			O->SetBoolField(TEXT("partial"), bValid && NavPath->IsPartial());
			O->SetNumberField(TEXT("length"), bValid ? NavPath->GetPathLength() : 0.0);
			TArray<TSharedPtr<FJsonValue>> Points;
			if (bValid)
			{
				for (const FVector& P : NavPath->PathPoints)
				{
					if (Points.Num() >= SwarmQA::MaxPathPoints)
					{
						break;
					}
					Points.Add(MakeShared<FJsonValueArray>(SwarmQA::VecOf(P)));
				}
			}
			O->SetArrayField(TEXT("points"), Points);
			O->SetObjectField(TEXT("from_projection"), Project(From));
			O->SetObjectField(TEXT("to_projection"), Project(To));
		}
		else
		{
			O->SetStringField(TEXT("error"), Err);
		}
		Reply->SetObjectField(TEXT("path"), O);
	}

	TArray<TSharedPtr<FJsonValue>> Agents;
	for (TActorIterator<APawn> It(World); It && Agents.Num() < SwarmQA::MaxNavAgents; ++It)
	{
		APawn* Pawn = *It;
		AAIController* AI = Cast<AAIController>(Pawn->GetController());
		if (!AI)
		{
			continue;
		}
		TSharedRef<FJsonObject> O = MakeShared<FJsonObject>();
		O->SetStringField(TEXT("name"), Pawn->GetName());
		O->SetStringField(TEXT("controller"), AI->GetName());
		O->SetArrayField(TEXT("position"), SwarmQA::VecOf(Pawn->GetActorLocation()));
		const double Speed = Pawn->GetVelocity().Size();
		O->SetNumberField(TEXT("speed"), Speed);
		const EPathFollowingStatus::Type Status = AI->GetMoveStatus();
		O->SetStringField(TEXT("move_status"), SwarmQA::MoveStatusName(Status));
		const TSharedRef<FJsonObject> Here = Project(Pawn->GetActorLocation());
		O->SetObjectField(TEXT("navmesh_projection"), Here);
		if (const UPathFollowingComponent* PF = AI->GetPathFollowingComponent())
		{
			if (const AActor* Goal = PF->GetMoveGoal())
			{
				O->SetStringField(TEXT("goal_actor"), Goal->GetName());
			}
			const FNavPathSharedPtr Path = PF->GetPath();
			const bool bHasPath = Path.IsValid() && Path->IsValid();
			O->SetBoolField(TEXT("has_path"), bHasPath);
			if (bHasPath)
			{
				O->SetBoolField(TEXT("path_partial"), Path->IsPartial());
				O->SetNumberField(TEXT("path_points"), Path->GetPathPoints().Num());
				O->SetNumberField(TEXT("path_index"), PF->GetCurrentPathIndex());
				O->SetArrayField(TEXT("next_target"), SwarmQA::VecOf(PF->GetCurrentTargetLocation()));
			}
		}
		bool bOnNav = false;
		Here->TryGetBoolField(TEXT("on_navmesh"), bOnNav);
		if (!bOnNav)
		{
			Problem(FString::Printf(TEXT("%s is not on the navmesh at its position (within extent %.0f,%.0f,%.0f): it cannot path"), *Pawn->GetName(), Extent.X, Extent.Y, Extent.Z));
		}
		else if (Status == EPathFollowingStatus::Moving && Speed < 1.0)
		{
			Problem(FString::Printf(TEXT("%s is 'moving' but has ~0 speed: blocked by collision, or its movement component cannot move"), *Pawn->GetName()));
		}
		Agents.Add(MakeShared<FJsonValueObject>(O));
	}
	Reply->SetArrayField(TEXT("ai_agents"), Agents);
	Reply->SetArrayField(TEXT("problems"), Problems);
	return Reply;
}

UWorld* USwarmQASubsystem::GameWorld() const
{
	const UGameInstance* GI = GetGameInstance();
	return GI ? GI->GetWorld() : nullptr;
}

FString USwarmQASubsystem::LevelName() const
{
	const UWorld* World = GameWorld();
	return World ? UGameplayStatics::GetCurrentLevelName(World, true) : FString(TEXT("unknown"));
}

FString USwarmQASubsystem::LabelFor(const UObject* Obj) const
{
	if (const FString* Found = QALabels.Find(Obj))
	{
		return *Found;
	}
	if (const AActor* Actor = Cast<AActor>(Obj))
	{
		for (const FName& Tag : Actor->Tags)
		{
			const FString TagStr = Tag.ToString();
			if (TagStr.StartsWith(TEXT("qa:")))
			{
				return TagStr.Mid(3);
			}
		}
	}
	return FString();
}

void USwarmQASubsystem::SetQALabel(const UObject* WorldContext, UObject* Target, const FString& Label)
{
	if (USwarmQASubsystem* Self = Get(WorldContext))
	{
		Self->QALabels.Add(Target, Label);
	}
}

TSharedRef<FJsonObject> USwarmQASubsystem::BuildState()
{
	TSharedRef<FJsonObject> State = MakeShared<FJsonObject>();
	State->SetNumberField(TEXT("timestamp"), FDateTime::UtcNow().ToUnixTimestampDecimal());
	State->SetStringField(TEXT("engine"), TEXT("unreal"));
	State->SetStringField(TEXT("level"), LevelName());

	UWorld* World = GameWorld();
	// paused: the game is paused (gameplay input does not run and nothing advances).
	// in_checkpoint: it is the TestHarness holding it there until harness_step.
	State->SetBoolField(TEXT("paused"), World && UGameplayStatics::IsGamePaused(World));
	State->SetBoolField(TEXT("in_checkpoint"), !!CheckpointCallback);
	TSharedRef<FJsonObject> Root = MakeShared<FJsonObject>();
	Root->SetStringField(TEXT("name"), TEXT("root"));
	Root->SetStringField(TEXT("type"), TEXT("World"));
	Root->SetStringField(TEXT("path"), TEXT("/root"));
	TArray<TSharedPtr<FJsonValue>> RootChildren;

	// Level: actors with world positions (Godot Node2D/3D equivalent)
	TSharedRef<FJsonObject> LevelNode = MakeShared<FJsonObject>();
	const FString LevelPath = TEXT("/root/") + LevelName();
	LevelNode->SetStringField(TEXT("name"), LevelName());
	LevelNode->SetStringField(TEXT("type"), TEXT("Level"));
	LevelNode->SetStringField(TEXT("path"), LevelPath);
	TArray<TSharedPtr<FJsonValue>> Actors;
	if (World)
	{
		for (TActorIterator<AActor> It(World); It && Actors.Num() < SwarmQA::MaxActors; ++It)
		{
			AActor* Actor = *It;
			TSharedRef<FJsonObject> A = MakeShared<FJsonObject>();
			A->SetStringField(TEXT("name"), Actor->GetName());
			A->SetStringField(TEXT("type"), Actor->GetClass()->GetName());
			A->SetStringField(TEXT("path"), LevelPath + TEXT("/") + Actor->GetName());
			A->SetBoolField(TEXT("visible"), !Actor->IsHidden());
			const FVector L = Actor->GetActorLocation();
			A->SetArrayField(TEXT("position"), SwarmQA::Vec({ L.X, L.Y, L.Z }));
			const FString Label = LabelFor(Actor);
			if (!Label.IsEmpty())
			{
				A->SetStringField(TEXT("qa_label"), Label);
			}
			Actors.Add(MakeShared<FJsonValueObject>(A));
		}
	}
	LevelNode->SetArrayField(TEXT("children"), Actors);
	RootChildren.Add(MakeShared<FJsonValueObject>(LevelNode));

	// UI: widget hierarchy with pixel bounds (Godot Control equivalent)
	TSharedRef<FJsonObject> UINode = MakeShared<FJsonObject>();
	UINode->SetStringField(TEXT("name"), TEXT("UI"));
	UINode->SetStringField(TEXT("type"), TEXT("Viewport"));
	UINode->SetStringField(TEXT("path"), TEXT("/root/UI"));
	TArray<TSharedPtr<FJsonValue>> TopWidgets;
	if (World)
	{
		TArray<UUserWidget*> Widgets;
		UWidgetBlueprintLibrary::GetAllWidgetsOfClass(World, Widgets, UUserWidget::StaticClass(), true);
		int32 Budget = SwarmQA::MaxWidgets;
		for (UUserWidget* W : Widgets)
		{
			if (W && Budget > 0)
			{
				TopWidgets.Add(MakeShared<FJsonValueObject>(ExportWidget(W, TEXT("/root/UI"), Budget)));
			}
		}
	}
	UINode->SetArrayField(TEXT("children"), TopWidgets);
	RootChildren.Add(MakeShared<FJsonValueObject>(UINode));
	Root->SetArrayField(TEXT("children"), RootChildren);
	State->SetObjectField(TEXT("scene_tree"), Root);

	// game_state from the first ISwarmQAStateProvider
	TSharedPtr<FJsonObject> GameState = MakeShared<FJsonObject>();
	APlayerController* PC = World ? World->GetFirstPlayerController() : nullptr;
	TArray<UObject*> Candidates = {
		World ? World->GetAuthGameMode() : nullptr,
		World ? World->GetGameState() : nullptr,
		PC,
		PC ? PC->GetPawn() : nullptr,
	};
	for (UObject* Obj : Candidates)
	{
		if (Obj && Obj->GetClass()->ImplementsInterface(USwarmQAStateProvider::StaticClass()))
		{
			const TSharedPtr<FJsonObject> Parsed = ParseJson(ISwarmQAStateProvider::Execute_GetQAStateJson(Obj));
			if (Parsed.IsValid())
			{
				GameState = Parsed;
			}
			break;
		}
	}
	State->SetObjectField(TEXT("game_state"), GameState);
	State->SetStringField(TEXT("mouse_mode"), (PC && PC->bShowMouseCursor) ? TEXT("visible") : TEXT("captured"));
	State->SetNumberField(TEXT("time_scale"), World ? UGameplayStatics::GetGlobalTimeDilation(World) : 1.0);
	return State;
}

void USwarmQASubsystem::ForEachViewportWidget(TFunctionRef<void(UWidget*, const FString&)> Fn) const
{
	UWorld* World = GameWorld();
	if (!World)
	{
		return;
	}
	TArray<UUserWidget*> Widgets;
	UWidgetBlueprintLibrary::GetAllWidgetsOfClass(World, Widgets, UUserWidget::StaticClass(), true);

	TFunction<void(UWidget*, const FString&)> Walk = [&](UWidget* Widget, const FString& ParentPath)
	{
		if (!Widget)
		{
			return;
		}
		const FString Path = ParentPath + TEXT("/") + Widget->GetName();
		Fn(Widget, Path);
		if (UUserWidget* UW = Cast<UUserWidget>(Widget))
		{
			if (UW->WidgetTree)
			{
				Walk(UW->WidgetTree->RootWidget, Path);
			}
		}
		else if (UPanelWidget* Panel = Cast<UPanelWidget>(Widget))
		{
			for (UWidget* Child : Panel->GetAllChildren())
			{
				Walk(Child, Path);
			}
		}
	};
	for (UUserWidget* W : Widgets)
	{
		Walk(W, TEXT("/root/UI"));
	}
}

TSharedRef<FJsonObject> USwarmQASubsystem::ExportWidget(UWidget* Widget, const FString& ParentPath, int32& Budget) const
{
	--Budget;
	const FString Path = ParentPath + TEXT("/") + Widget->GetName();
	TSharedRef<FJsonObject> Node = MakeShared<FJsonObject>();
	Node->SetStringField(TEXT("name"), Widget->GetName());
	Node->SetStringField(TEXT("type"), Widget->GetClass()->GetName());
	Node->SetStringField(TEXT("path"), Path);
	Node->SetBoolField(TEXT("visible"), Widget->IsVisible());
	const FString Label = LabelFor(Widget);
	if (!Label.IsEmpty())
	{
		Node->SetStringField(TEXT("qa_label"), Label);
	}
	FBox2D Bounds;
	if (WidgetPixelBounds(Widget, Bounds))
	{
		Node->SetArrayField(TEXT("position"), SwarmQA::Vec({ Bounds.Min.X, Bounds.Min.Y }));
		Node->SetArrayField(TEXT("bounds"), SwarmQA::Vec({ Bounds.Min.X, Bounds.Min.Y, Bounds.GetSize().X, Bounds.GetSize().Y }));
	}
	TArray<UWidget*> Children;
	if (UUserWidget* UW = Cast<UUserWidget>(Widget))
	{
		if (UW->WidgetTree && UW->WidgetTree->RootWidget)
		{
			Children.Add(UW->WidgetTree->RootWidget);
		}
	}
	else if (UPanelWidget* Panel = Cast<UPanelWidget>(Widget))
	{
		Children = Panel->GetAllChildren();
	}
	TArray<TSharedPtr<FJsonValue>> Out;
	for (UWidget* Child : Children)
	{
		if (Child && Budget > 0)
		{
			Out.Add(MakeShared<FJsonValueObject>(ExportWidget(Child, Path, Budget)));
		}
	}
	if (Out.Num() > 0)
	{
		Node->SetArrayField(TEXT("children"), Out);
	}
	return Node;
}

bool USwarmQASubsystem::WidgetPixelBounds(UWidget* Widget, FBox2D& OutBounds) const
{
	UWorld* World = GameWorld();
	UGameViewportClient* GVC = World ? World->GetGameViewport() : nullptr;
	const TSharedPtr<SViewport> ViewportWidget = GVC ? GVC->GetGameViewportWidget() : nullptr;
	if (!Widget || !ViewportWidget.IsValid() || !GVC->Viewport)
	{
		return false;
	}
	const FGeometry& G = Widget->GetCachedGeometry();
	if (G.GetLocalSize().IsNearlyZero())
	{
		return false;
	}
	const FGeometry& VG = ViewportWidget->GetCachedGeometry();
	const FVector2D VLocal = VG.GetLocalSize();
	const FIntPoint Pixels = GVC->Viewport->GetSizeXY();
	if (VLocal.X <= 0 || VLocal.Y <= 0)
	{
		return false;
	}
	const FVector2D Scale(Pixels.X / VLocal.X, Pixels.Y / VLocal.Y);
	const FVector2D TL = VG.AbsoluteToLocal(G.GetAbsolutePosition()) * Scale;
	const FVector2D BR = VG.AbsoluteToLocal(G.GetAbsolutePosition() + G.GetAbsoluteSize()) * Scale;
	OutBounds = FBox2D(TL, BR);
	return true;
}

bool USwarmQASubsystem::PixelToAbsolute(const FVector2D& Pixel, FVector2D& OutAbsolute) const
{
	UWorld* World = GameWorld();
	UGameViewportClient* GVC = World ? World->GetGameViewport() : nullptr;
	const TSharedPtr<SViewport> ViewportWidget = GVC ? GVC->GetGameViewportWidget() : nullptr;
	if (!ViewportWidget.IsValid() || !GVC->Viewport)
	{
		return false;
	}
	const FGeometry& VG = ViewportWidget->GetCachedGeometry();
	const FIntPoint Pixels = GVC->Viewport->GetSizeXY();
	if (Pixels.X <= 0 || Pixels.Y <= 0)
	{
		return false;
	}
	const FVector2D Local(Pixel.X * VG.GetLocalSize().X / Pixels.X, Pixel.Y * VG.GetLocalSize().Y / Pixels.Y);
	OutAbsolute = VG.LocalToAbsolute(Local);
	return true;
}

FString USwarmQASubsystem::WidgetLabel(UWidget* Widget) const
{
	const FString Explicit = LabelFor(Widget);
	if (!Explicit.IsEmpty())
	{
		return Explicit;
	}
	if (const UTextBlock* Text = Cast<UTextBlock>(Widget)) { return Text->GetText().ToString(); }
	if (const URichTextBlock* Rich = Cast<URichTextBlock>(Widget)) { return Rich->GetText().ToString(); }
	if (const UEditableTextBox* Box = Cast<UEditableTextBox>(Widget)) { return Box->GetText().ToString(); }
	if (const UEditableText* Edit = Cast<UEditableText>(Widget)) { return Edit->GetText().ToString(); }
	if (Cast<UButton>(Widget) || Cast<UCheckBox>(Widget))
	{
		const FString Inner = InnerText(Widget);
		if (!Inner.IsEmpty())
		{
			return Inner;
		}
	}
	return Widget->GetName();
}

FString USwarmQASubsystem::InnerText(UWidget* Widget)
{
	if (const UTextBlock* Text = Cast<UTextBlock>(Widget)) { return Text->GetText().ToString(); }
	if (const URichTextBlock* Rich = Cast<URichTextBlock>(Widget)) { return Rich->GetText().ToString(); }
	if (UPanelWidget* Panel = Cast<UPanelWidget>(Widget))
	{
		for (UWidget* Child : Panel->GetAllChildren())
		{
			const FString Inner = InnerText(Child);
			if (!Inner.IsEmpty())
			{
				return Inner;
			}
		}
	}
	return FString();
}

TSharedRef<FJsonObject> USwarmQASubsystem::BuildA11yTree()
{
	TArray<TSharedPtr<FJsonValue>> Elements;
	ForEachViewportWidget([&](UWidget* Widget, const FString& Path)
	{
		if (Elements.Num() >= SwarmQA::MaxWidgets || !Widget->IsVisible() || Cast<UUserWidget>(Widget))
		{
			return;
		}
		for (UWidget* P = Widget->GetParent(); P; P = P->GetParent())
		{
			if (!P->IsVisible())
			{
				return;
			}
		}
		FBox2D Bounds;
		if (!WidgetPixelBounds(Widget, Bounds))
		{
			return;
		}
		FString Role = TEXT("widget");
		if (Cast<UButton>(Widget) || Cast<UCheckBox>(Widget)) { Role = TEXT("button"); }
		else if (Cast<UTextBlock>(Widget) || Cast<URichTextBlock>(Widget)) { Role = TEXT("label"); }
		else if (Cast<UEditableText>(Widget) || Cast<UEditableTextBox>(Widget) || Cast<UMultiLineEditableTextBox>(Widget)) { Role = TEXT("input"); }
		else if (Cast<UProgressBar>(Widget)) { Role = TEXT("progressbar"); }
		else if (Cast<USlider>(Widget) || Cast<USpinBox>(Widget)) { Role = TEXT("slider"); }
		else if (Cast<UListView>(Widget) || Cast<UComboBoxString>(Widget)) { Role = TEXT("listbox"); }

		TSharedRef<FJsonObject> E = MakeShared<FJsonObject>();
		E->SetStringField(TEXT("role"), Role);
		E->SetStringField(TEXT("label"), WidgetLabel(Widget));
		const FString Explicit = LabelFor(Widget);
		if (!Explicit.IsEmpty())
		{
			E->SetStringField(TEXT("qa_label"), Explicit);
		}
		E->SetStringField(TEXT("path"), Path);
		E->SetArrayField(TEXT("bounds"), SwarmQA::Vec({ Bounds.Min.X, Bounds.Min.Y, Bounds.GetSize().X, Bounds.GetSize().Y }));
		E->SetBoolField(TEXT("visible"), true);
		Elements.Add(MakeShared<FJsonValueObject>(E));
	});
	TSharedRef<FJsonObject> Reply = MakeShared<FJsonObject>();
	Reply->SetArrayField(TEXT("a11y_tree"), Elements);
	return Reply;
}

TSharedRef<FJsonObject> USwarmQASubsystem::Screenshot()
{
	UWorld* World = GameWorld();
	UGameViewportClient* GVC = World ? World->GetGameViewport() : nullptr;
	FViewport* Viewport = GVC ? GVC->Viewport : nullptr;
	if (!Viewport)
	{
		return Error(TEXT("no viewport"));
	}
	const FIntPoint Size = Viewport->GetSizeXY();
	if (Size.X <= 0 || Size.Y <= 0)
	{
		return Error(TEXT("viewport has no size"));
	}
	// Capture through Slate so UMG is included (ReadPixels returns only the 3D
	// scene), then match viewport pixels -- the coordinate space of clicks and
	// a11y bounds -- even when the backbuffer is HiDPI.
	TArray<FColor> Pixels;
	const TSharedPtr<SViewport> ViewportWidget = GVC->GetGameViewportWidget();
	FIntVector Captured(0, 0, 0);
	TArray<FColor> Raw;
	if (FSlateApplication::IsInitialized() && ViewportWidget.IsValid()
		&& FSlateApplication::Get().TakeScreenshot(ViewportWidget.ToSharedRef(), Raw, Captured)
		&& Captured.X > 0 && Captured.Y > 0 && Raw.Num() == Captured.X * Captured.Y)
	{
		if (Captured.X == Size.X && Captured.Y == Size.Y)
		{
			Pixels = MoveTemp(Raw);
		}
		else
		{
			FImageUtils::ImageResize(Captured.X, Captured.Y, Raw, Size.X, Size.Y, Pixels, false);
		}
	}
	else if (!Viewport->ReadPixels(Pixels) || Pixels.Num() != Size.X * Size.Y)
	{
		return Error(TEXT("could not capture the viewport (is the game running with -nullrhi? use -RenderOffScreen)"));
	}
	for (FColor& C : Pixels)
	{
		C.A = 255;
	}
	IImageWrapperModule& Images = FModuleManager::LoadModuleChecked<IImageWrapperModule>(TEXT("ImageWrapper"));
	const TSharedPtr<IImageWrapper> Png = Images.CreateImageWrapper(EImageFormat::PNG);
	if (!Png.IsValid() || !Png->SetRaw(Pixels.GetData(), Pixels.Num() * sizeof(FColor), Size.X, Size.Y, ERGBFormat::BGRA, 8))
	{
		return Error(TEXT("png encode failed"));
	}
	const TArray64<uint8> Compressed = Png->GetCompressed();
	TSharedRef<FJsonObject> Reply = MakeShared<FJsonObject>();
	Reply->SetStringField(TEXT("image_base64"), FBase64::Encode(Compressed.GetData(), static_cast<uint32>(Compressed.Num())));
	Reply->SetNumberField(TEXT("width"), Size.X);
	Reply->SetNumberField(TEXT("height"), Size.Y);
	return Reply;
}

// ---------------------------------------------------------------------------
// Input
// ---------------------------------------------------------------------------

void USwarmQASubsystem::MouseMove(const FVector2D& Pixel)
{
	FVector2D Abs;
	if (!FSlateApplication::IsInitialized() || !PixelToAbsolute(Pixel, Abs))
	{
		return;
	}
	FVector2D LastAbs = Abs;
	PixelToAbsolute(LastMousePixel, LastAbs);
	FSlateApplication& Slate = FSlateApplication::Get();
	const FPointerEvent Event(0, FSlateApplicationBase::CursorPointerIndex, Abs, LastAbs, Slate.GetPressedMouseButtons(),
		EKeys::Invalid, 0.0f, Slate.GetModifierKeys());
	Slate.SetCursorPos(Abs);
	Slate.ProcessMouseMoveEvent(Event);
	LastMousePixel = Pixel;
}

void USwarmQASubsystem::MouseButton(const FVector2D& Pixel, const FKey& Button, bool bDown)
{
	FVector2D Abs;
	if (!FSlateApplication::IsInitialized() || !PixelToAbsolute(Pixel, Abs))
	{
		return;
	}
	FSlateApplication& Slate = FSlateApplication::Get();
	TSet<FKey> Pressed = Slate.GetPressedMouseButtons();
	if (bDown) { Pressed.Add(Button); } else { Pressed.Remove(Button); }
	const FPointerEvent Event(0, FSlateApplicationBase::CursorPointerIndex, Abs, Abs, Pressed, Button, 0.0f, Slate.GetModifierKeys());
	if (bDown)
	{
		Slate.ProcessMouseButtonDownEvent(nullptr, Event);
	}
	else
	{
		Slate.ProcessMouseButtonUpEvent(Event);
	}
}

void USwarmQASubsystem::Click(const FVector2D& Pixel, const FKey& Button)
{
	MouseMove(Pixel);
	MouseButton(Pixel, Button, true);
	MouseButton(Pixel, Button, false);
}

void USwarmQASubsystem::Wheel(const FVector2D& Pixel, float Delta)
{
	FVector2D Abs;
	if (!FSlateApplication::IsInitialized() || !PixelToAbsolute(Pixel, Abs))
	{
		return;
	}
	MouseMove(Pixel);
	FSlateApplication& Slate = FSlateApplication::Get();
	const FPointerEvent Event(0, FSlateApplicationBase::CursorPointerIndex, Abs, Abs, Slate.GetPressedMouseButtons(),
		EKeys::Invalid, Delta, Slate.GetModifierKeys());
	Slate.ProcessMouseWheelOrGestureEvent(Event, nullptr);
}

void USwarmQASubsystem::KeyEvent(const FKey& Key, bool bDown)
{
	if (!FSlateApplication::IsInitialized() || !Key.IsValid())
	{
		return;
	}
	FSlateApplication& Slate = FSlateApplication::Get();
	if (bDown && !bMenuKeyContext)
	{
		// A clicked UMG button keeps keyboard focus, so a human's next key press
		// goes to the game only after the game takes focus back. Gameplay keys go
		// to the game viewport unless the player is typing into a text field;
		// menu navigation (ui_* actions) keeps the widget focus.
		const TSharedPtr<SWidget> Focused = Slate.GetKeyboardFocusedWidget();
		const FString FocusedType = Focused.IsValid() ? Focused->GetTypeAsString() : FString();
		if (!FocusedType.Contains(TEXT("EditableText")))
		{
			Slate.SetAllUserFocusToGameViewport(EFocusCause::SetDirectly);
		}
	}
	const uint32* KeyCode = nullptr;
	const uint32* CharCode = nullptr;
	FInputKeyManager::Get().GetCodesFromKey(Key, KeyCode, CharCode);
	const FKeyEvent Event(Key, Slate.GetModifierKeys(), 0, false, CharCode ? *CharCode : 0, KeyCode ? *KeyCode : 0);
	if (bDown)
	{
		Slate.ProcessKeyDownEvent(Event);
	}
	else
	{
		Slate.ProcessKeyUpEvent(Event);
	}
}

void USwarmQASubsystem::HoldKey(const FKey& Key, double Seconds, double Now)
{
	KeyEvent(Key, true);
	Timers.Add({ Now + Seconds, [this, Key]() { KeyEvent(Key, false); } });
}

FKey USwarmQASubsystem::ParseKey(const FString& Raw)
{
	const FString Name = Raw.TrimStartAndEnd().ToLower();
	static const TMap<FString, FKey> Named = {
		{ TEXT("space"), EKeys::SpaceBar }, { TEXT("enter"), EKeys::Enter }, { TEXT("return"), EKeys::Enter },
		{ TEXT("escape"), EKeys::Escape }, { TEXT("esc"), EKeys::Escape }, { TEXT("tab"), EKeys::Tab },
		{ TEXT("backspace"), EKeys::BackSpace }, { TEXT("delete"), EKeys::Delete },
		{ TEXT("up"), EKeys::Up }, { TEXT("down"), EKeys::Down }, { TEXT("left"), EKeys::Left }, { TEXT("right"), EKeys::Right },
		{ TEXT("shift"), EKeys::LeftShift }, { TEXT("ctrl"), EKeys::LeftControl }, { TEXT("control"), EKeys::LeftControl },
		{ TEXT("alt"), EKeys::LeftAlt }, { TEXT("cmd"), EKeys::LeftCommand }, { TEXT("meta"), EKeys::LeftCommand },
		{ TEXT("0"), EKeys::Zero }, { TEXT("1"), EKeys::One }, { TEXT("2"), EKeys::Two }, { TEXT("3"), EKeys::Three },
		{ TEXT("4"), EKeys::Four }, { TEXT("5"), EKeys::Five }, { TEXT("6"), EKeys::Six }, { TEXT("7"), EKeys::Seven },
		{ TEXT("8"), EKeys::Eight }, { TEXT("9"), EKeys::Nine },
		{ TEXT("ui_accept"), EKeys::Enter }, { TEXT("ui_cancel"), EKeys::Escape },
		{ TEXT("ui_up"), EKeys::Up }, { TEXT("ui_down"), EKeys::Down }, { TEXT("ui_left"), EKeys::Left }, { TEXT("ui_right"), EKeys::Right },
	};
	if (const FKey* Found = Named.Find(Name))
	{
		return *Found;
	}
	if (Name.Len() == 1 && FChar::IsAlpha(Name[0]))
	{
		return FKey(FName(*Name.ToUpper()));
	}
	FKey Direct{ FName(*Raw.TrimStartAndEnd()) };
	return Direct.IsValid() ? Direct : EKeys::Invalid;
}

UEnhancedInputLocalPlayerSubsystem* USwarmQASubsystem::EnhancedInput() const
{
	UWorld* World = GameWorld();
	APlayerController* PC = World ? World->GetFirstPlayerController() : nullptr;
	ULocalPlayer* LP = PC ? PC->GetLocalPlayer() : nullptr;
	return LP ? LP->GetSubsystem<UEnhancedInputLocalPlayerSubsystem>() : nullptr;
}

UInputAction* USwarmQASubsystem::FindInputAction(const FString& Name) const
{
	const FString Prefixed = TEXT("IA_") + Name;
	for (TObjectIterator<UInputAction> It; It; ++It)
	{
		const FString ActionName = It->GetName();
		if (ActionName.Equals(Name, ESearchCase::IgnoreCase) || ActionName.Equals(Prefixed, ESearchCase::IgnoreCase))
		{
			return *It;
		}
	}
	return nullptr;
}

bool USwarmQASubsystem::FireAction(const FString& Name, double HoldSeconds, double Now)
{
	UInputAction* Action = FindInputAction(Name);
	UEnhancedInputLocalPlayerSubsystem* EI = EnhancedInput();
	if (Action && EI)
	{
		const FInputActionValue Value(Action->ValueType, FVector(1.0, 0.0, 0.0));
		if (HoldSeconds > 0.0)
		{
			EI->StartContinuousInputInjectionForAction(Action, Value, {}, {});
			TWeakObjectPtr<UInputAction> WeakAction = Action;
			Timers.Add({ Now + HoldSeconds, [this, WeakAction]()
			{
				if (UEnhancedInputLocalPlayerSubsystem* Sub = EnhancedInput())
				{
					if (WeakAction.IsValid()) { Sub->StopContinuousInputInjectionForAction(WeakAction.Get()); }
				}
			} });
		}
		else
		{
			EI->InjectInputForAction(Action, Value, {}, {});
		}
		return true;
	}
	// No Enhanced Input action by that name: treat it as a key (ui_accept -> Enter, "space", "w"...)
	const FKey Key = ParseKey(Name);
	if (!Key.IsValid())
	{
		return false;
	}
	bMenuKeyContext = Name.StartsWith(TEXT("ui_"));
	HoldKey(Key, HoldSeconds > 0.0 ? HoldSeconds : 0.05, Now);
	bMenuKeyContext = false;
	return true;
}

bool USwarmQASubsystem::SetPersistentAction(const FString& Name, bool bPressed)
{
	UInputAction* Action = FindInputAction(Name);
	UEnhancedInputLocalPlayerSubsystem* EI = EnhancedInput();
	if (Action && EI)
	{
		if (bPressed)
		{
			EI->StartContinuousInputInjectionForAction(Action, FInputActionValue(Action->ValueType, FVector(1.0, 0.0, 0.0)), {}, {});
		}
		else
		{
			EI->StopContinuousInputInjectionForAction(Action);
		}
		return true;
	}
	const FKey Key = ParseKey(Name);
	if (!Key.IsValid())
	{
		return false;
	}
	KeyEvent(Key, bPressed);
	return true;
}

TSharedRef<FJsonObject> USwarmQASubsystem::HandleInput(const TSharedRef<FJsonObject>& Cmd)
{
	const double Now = FPlatformTime::Seconds();
	const FString Type = SwarmQA::Str(Cmd, TEXT("type"), TEXT("action"));
	const FVector2D Pos(SwarmQA::Num(Cmd, TEXT("x"), 0), SwarmQA::Num(Cmd, TEXT("y"), 0));

	if (Type == TEXT("click"))
	{
		Click(Pos, EKeys::LeftMouseButton);
	}
	else if (Type == TEXT("right_click"))
	{
		Click(Pos, EKeys::RightMouseButton);
	}
	else if (Type == TEXT("double_click"))
	{
		Click(Pos, EKeys::LeftMouseButton);
		FVector2D Abs;
		if (FSlateApplication::IsInitialized() && PixelToAbsolute(Pos, Abs))
		{
			FSlateApplication& Slate = FSlateApplication::Get();
			const FPointerEvent Event(0, FSlateApplicationBase::CursorPointerIndex, Abs, Abs, TSet<FKey>{ EKeys::LeftMouseButton },
				EKeys::LeftMouseButton, 0.0f, Slate.GetModifierKeys());
			Slate.ProcessMouseButtonDoubleClickEvent(nullptr, Event);
			MouseButton(Pos, EKeys::LeftMouseButton, false);
		}
	}
	else if (Type == TEXT("move"))
	{
		MouseMove(Pos);
	}
	else if (Type == TEXT("scroll"))
	{
		Wheel(Pos, static_cast<float>(SwarmQA::Num(Cmd, TEXT("delta"), 1)));
	}
	else if (Type == TEXT("drag"))
	{
		const FVector2D From(SwarmQA::Num(Cmd, TEXT("x1"), 0), SwarmQA::Num(Cmd, TEXT("y1"), 0));
		const FVector2D To(SwarmQA::Num(Cmd, TEXT("x2"), 0), SwarmQA::Num(Cmd, TEXT("y2"), 0));
		const double Duration = FMath::Max(SwarmQA::Num(Cmd, TEXT("duration"), 0.3), 0.02);
		MouseMove(From);
		MouseButton(From, EKeys::LeftMouseButton, true);
		constexpr int32 Steps = 10;
		for (int32 i = 1; i <= Steps; ++i)
		{
			const FVector2D P = FMath::Lerp(From, To, static_cast<double>(i) / Steps);
			Timers.Add({ Now + Duration * i / Steps, [this, P]() { MouseMove(P); } });
		}
		Timers.Add({ Now + Duration + 0.01, [this, To]() { MouseButton(To, EKeys::LeftMouseButton, false); } });
	}
	else if (Type == TEXT("key"))
	{
		const FKey Key = ParseKey(SwarmQA::Str(Cmd, TEXT("key")));
		if (!Key.IsValid())
		{
			return Error(TEXT("unknown key: ") + SwarmQA::Str(Cmd, TEXT("key")));
		}
		HoldKey(Key, SwarmQA::Num(Cmd, TEXT("duration"), 0.1), Now);
	}
	else if (Type == TEXT("key_combo"))
	{
		const TArray<TSharedPtr<FJsonValue>>* Keys = nullptr;
		if (Cmd->TryGetArrayField(TEXT("keys"), Keys))
		{
			for (const TSharedPtr<FJsonValue>& K : *Keys)
			{
				HoldKey(ParseKey(K->AsString()), 0.1, Now);
			}
		}
	}
	else if (Type == TEXT("hold"))
	{
		const FString Action = SwarmQA::Str(Cmd, TEXT("action"), TEXT("ui_accept"));
		if (!FireAction(Action, FMath::Max(SwarmQA::Num(Cmd, TEXT("duration"), 0.5), 0.02), Now))
		{
			return Error(TEXT("input action not found: ") + Action);
		}
	}
	else // "action" and legacy bare input
	{
		const FString Action = SwarmQA::Str(Cmd, TEXT("action"), TEXT("ui_accept"));
		if (!FireAction(Action, 0.0, Now))
		{
			return Error(TEXT("input action not found: ") + Action);
		}
	}
	return Ok();
}

TSharedRef<FJsonObject> USwarmQASubsystem::PressButton(const FString& Id)
{
	if (Id.IsEmpty())
	{
		return Error(TEXT("missing button id"));
	}
	UButton* Match = nullptr;
	ForEachViewportWidget([&](UWidget* Widget, const FString&)
	{
		UButton* Button = Cast<UButton>(Widget);
		if (!Match && Button && (Button->GetName().Equals(Id, ESearchCase::IgnoreCase)
			|| LabelFor(Button).Equals(Id, ESearchCase::IgnoreCase)
			|| InnerText(Button).Equals(Id, ESearchCase::IgnoreCase)))
		{
			Match = Button;
		}
	});
	if (!Match)
	{
		return Error(TEXT("button not found: ") + Id);
	}
	// The handler is fired directly, so it also fires for a button a player
	// could not press. Fire it anyway (tests rely on it) and say so.
	const TCHAR* Unreachable = nullptr;
	for (const UWidget* W = Match; W && !Unreachable; W = W->GetParent())
	{
		if (!W->IsVisible())
		{
			Unreachable = TEXT("hidden");
		}
	}
	if (!Unreachable && !Match->GetIsEnabled())
	{
		Unreachable = TEXT("disabled");
	}
	Match->OnClicked.Broadcast();
	TSharedRef<FJsonObject> Reply = Ok();
	if (Unreachable)
	{
		Reply->SetBoolField(FString(TEXT("button_")) + Unreachable, true);
		Reply->SetStringField(TEXT("note"), FString::Printf(TEXT("This button is %s, so a player could not have pressed it; its click handler was fired anyway. What happens next is not something a player can reach -- do not file it as a game bug."), Unreachable));
	}
	return Reply;
}

// ---------------------------------------------------------------------------
// Macros
// ---------------------------------------------------------------------------

void USwarmQASubsystem::QueueMacro(const TArray<TSharedPtr<FJsonValue>>& Actions)
{
	for (const TSharedPtr<FJsonValue>& V : Actions)
	{
		const TSharedPtr<FJsonObject>* Obj = nullptr;
		if (V.IsValid() && V->TryGetObject(Obj))
		{
			MacroSteps.Add(*Obj);
		}
	}
}

void USwarmQASubsystem::TickMacro(double Now)
{
	while (MacroSteps.Num() > 0 && Now >= MacroWaitUntil)
	{
		const TSharedPtr<FJsonObject> Step = MacroSteps[0];
		MacroSteps.RemoveAt(0);
		RunMacroStep(Step.ToSharedRef(), Now);
	}
}

void USwarmQASubsystem::RunMacroStep(const TSharedRef<FJsonObject>& Step, double Now)
{
	const FString Type = SwarmQA::Str(Step, TEXT("type"));
	if (Type == TEXT("wait"))
	{
		MacroWaitUntil = Now + SwarmQA::Num(Step, TEXT("seconds"), 0.1);
		return;
	}
	if (Type == TEXT("hold") || Type == TEXT("key") || Type == TEXT("drag"))
	{
		// These take time; later steps start after they finish (Godot awaits them)
		const double Duration = SwarmQA::Num(Step, TEXT("duration"), Type == TEXT("hold") ? 0.5 : (Type == TEXT("drag") ? 0.3 : 0.1));
		MacroWaitUntil = Now + Duration;
	}
	else if (Type == TEXT("key_combo"))
	{
		MacroWaitUntil = Now + 0.1;
	}
	HandleInput(Step);
}

// ---------------------------------------------------------------------------
// TestHarness
// ---------------------------------------------------------------------------

bool USwarmQASubsystem::IsTestHarnessEnabled(const UObject* WorldContext)
{
	const USwarmQASubsystem* Self = Get(WorldContext);
	return Self && Self->IsHarnessEnabled();
}

void USwarmQASubsystem::Checkpoint(TSharedRef<FJsonObject> State, TFunction<void(TSharedPtr<FJsonObject>)> OnAction)
{
	if (!HarnessListen || CheckpointCallback)
	{
		if (OnAction)
		{
			OnAction(MakeShared<FJsonObject>());
		}
		return;
	}
	CheckpointState = State;
	CheckpointCallback = MoveTemp(OnAction);
	bCheckpointSent = false;
	if (UWorld* World = GameWorld())
	{
		bPausedByCheckpoint = !UGameplayStatics::IsGamePaused(World);
		UGameplayStatics::SetGamePaused(World, true);
	}
}

void USwarmQASubsystem::TickHarness(double Now)
{
	if (!HarnessListen)
	{
		return;
	}

	if (CheckpointCallback)
	{
		// Game phase: the next connection receives the state, then replies with an action.
		if (!CheckpointConn.Socket)
		{
			TArray<FConn> Fresh;
			AcceptAll(HarnessListen, Fresh);
			if (Fresh.Num() == 0)
			{
				return;
			}
			CheckpointConn = MoveTemp(Fresh[0]);
			for (int32 i = 1; i < Fresh.Num(); ++i)
			{
				HarnessConns.Add(MoveTemp(Fresh[i]));
			}
		}
		if (!bCheckpointSent)
		{
			SendLine(CheckpointConn.Socket, ToJson(CheckpointState.ToSharedRef()));
			bCheckpointSent = true;
		}
		FString Line;
		if (!ReadLine(CheckpointConn, Line))
		{
			if (CheckpointConn.Socket && CheckpointConn.Socket->GetConnectionState() == SCS_Connected)
			{
				return;
			}
		}
		TSharedPtr<FJsonObject> Action = ParseJson(Line);
		if (Action.IsValid() && SwarmQA::Str(Action.ToSharedRef(), TEXT("type")) == TEXT("screenshot"))
		{
			// A picture request is not the checkpoint's action: answer it as a
			// second line and keep waiting, so the game stays at the checkpoint.
			SendLine(CheckpointConn.Socket, ToJson(HandleNav(Action.ToSharedRef())));
			CloseSocket(CheckpointConn.Socket);
			CheckpointConn = FConn();
			bCheckpointSent = false;
			return;
		}
		CloseSocket(CheckpointConn.Socket);
		CheckpointConn = FConn();
		CheckpointState.Reset();
		if (bPausedByCheckpoint)
		{
			if (UWorld* World = GameWorld())
			{
				UGameplayStatics::SetGamePaused(World, false);
			}
		}
		bPausedByCheckpoint = false;
		TFunction<void(TSharedPtr<FJsonObject>)> Callback = MoveTemp(CheckpointCallback);
		CheckpointCallback = nullptr;
		Callback(Action.IsValid() ? Action : MakeShared<FJsonObject>());
		return;
	}

	// Navigation phase: client sends a command, harness replies.
	AcceptAll(HarnessListen, HarnessConns);
	for (int32 i = HarnessConns.Num() - 1; i >= 0; --i)
	{
		FConn& Conn = HarnessConns[i];
		FString Line;
		const bool bHaveLine = ReadLine(Conn, Line);
		if (!bHaveLine && Now - Conn.AcceptedAt < SwarmQA::NavCommandWait)
		{
			continue;
		}
		TSharedPtr<FJsonObject> Cmd = bHaveLine ? ParseJson(Line) : nullptr;
		SendLine(Conn.Socket, ToJson(HandleNav(Cmd.IsValid() ? Cmd.ToSharedRef() : MakeShared<FJsonObject>())));
		CloseSocket(Conn.Socket);
		HarnessConns.RemoveAtSwap(i);
	}
}

TSharedRef<FJsonObject> USwarmQASubsystem::HandleNav(const TSharedRef<FJsonObject>& Cmd)
{
	const FString Type = SwarmQA::Str(Cmd, TEXT("type"), TEXT("wait"));
	TSharedRef<FJsonObject> Reply = MakeShared<FJsonObject>();
	Reply->SetStringField(TEXT("status"), TEXT("navigating"));
	Reply->SetStringField(TEXT("scene"), LevelName());

	if (Type == TEXT("goto_scene"))
	{
		const FString Path = SwarmQA::Str(Cmd, TEXT("path"));
		if (Path.IsEmpty())
		{
			return Error(TEXT("goto_scene requires a path"));
		}
		if (UWorld* World = GameWorld())
		{
			UGameplayStatics::OpenLevel(World, FName(*Path));
		}
		Reply->SetStringField(TEXT("action"), TEXT("goto_scene"));
		Reply->SetStringField(TEXT("path"), Path);
	}
	else if (Type == TEXT("press_button"))
	{
		const FString Id = SwarmQA::Str(Cmd, TEXT("id"));
		const TSharedRef<FJsonObject> Pressed = PressButton(Id);
		if (Pressed->HasField(TEXT("error")))
		{
			Pressed->SetStringField(TEXT("scene"), LevelName());
			return Pressed;
		}
		Reply->SetStringField(TEXT("action"), TEXT("press_button"));
		Reply->SetStringField(TEXT("id"), Id);
	}
	else if (Type == TEXT("input_action"))
	{
		const FString Action = SwarmQA::Str(Cmd, TEXT("action"), TEXT("ui_accept"));
		FireAction(Action, 0.0, FPlatformTime::Seconds());
		Reply->SetStringField(TEXT("action"), TEXT("input_action"));
		Reply->SetStringField(TEXT("action_name"), Action);
	}
	else if (Type == TEXT("screenshot"))
	{
		const TSharedRef<FJsonObject> Shot = Screenshot();
		if (Shot->HasField(TEXT("error")))
		{
			return Shot;
		}
		Reply->SetStringField(TEXT("image_base64"), Shot->GetStringField(TEXT("image_base64")));
	}
	return Reply;
}

// ---------------------------------------------------------------------------
// Blueprint checkpoint node
// ---------------------------------------------------------------------------

USwarmQACheckpointAction* USwarmQACheckpointAction::SwarmQACheckpoint(UObject* WorldContext, const FString& StateJson)
{
	USwarmQACheckpointAction* Node = NewObject<USwarmQACheckpointAction>();
	Node->Context = WorldContext;
	Node->State = StateJson;
	Node->RegisterWithGameInstance(WorldContext);
	return Node;
}

void USwarmQACheckpointAction::Activate()
{
	USwarmQASubsystem* QA = USwarmQASubsystem::Get(Context.Get());
	TSharedPtr<FJsonObject> Parsed;
	const TSharedRef<TJsonReader<>> Reader = TJsonReaderFactory<>::Create(State);
	if (!FJsonSerializer::Deserialize(Reader, Parsed) || !Parsed.IsValid())
	{
		Parsed = MakeShared<FJsonObject>();
	}
	if (!QA)
	{
		OnAction.Broadcast(TEXT("{}"));
		SetReadyToDestroy();
		return;
	}
	TWeakObjectPtr<USwarmQACheckpointAction> WeakThis = this;
	QA->Checkpoint(Parsed.ToSharedRef(), [WeakThis](TSharedPtr<FJsonObject> Action)
	{
		if (USwarmQACheckpointAction* Self = WeakThis.Get())
		{
			FString Out;
			const TSharedRef<TJsonWriter<>> Writer = TJsonWriterFactory<>::Create(&Out);
			FJsonSerializer::Serialize(Action.ToSharedRef(), Writer);
			Self->OnAction.Broadcast(Out);
			Self->SetReadyToDestroy();
		}
	});
}
