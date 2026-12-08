using System.Text.Json;

namespace Cove.PmvMaker;

public sealed record PathMapping(string ContainerPrefix, string HostPrefix);

public sealed class FolderPickerRequest
{
    public string Kind { get; set; } = "";
    public string InitialPath { get; set; } = "";
}

public sealed class PmvSettings
{
    public string CompanionMode { get; set; } = "auto";
    public string CompanionUrl { get; set; } = "http://127.0.0.1:8765";
    public string CompanionToken { get; set; } = "";
    public bool CompanionConfigured { get; set; }
    public bool SkipSetupChecks { get; set; }
    public string OutputFolder { get; set; } = "";
    public string ProjectFolder { get; set; } = "";
    public string MusicFolder { get; set; } = "";
    public string DefaultAudioKind { get; set; } = "cove";
    public string DefaultFaceGender { get; set; } = "female";
    public List<PathMapping> PathMappings { get; set; } = [];
    public int ColorDefaultsVersion { get; set; } = 1;
    public int FaceDefaultsVersion { get; set; } = 1;
    public int CodecDefaultsVersion { get; set; } = 1;
    public PmvOptions Defaults { get; set; } = new();
}

public sealed class PmvOptions
{
    public string EffectIntensity { get; set; } = "bold";
    public bool SlideTransitions { get; set; } = true;
    public bool ZoomTransitions { get; set; } = true;
    public bool ShakeTransitions { get; set; } = true;
    public bool BlurTransitions { get; set; } = true;
    public bool SmoothMorph { get; set; } = true;
    public bool SwirlyBokeh { get; set; } = true;
    public bool AnamorphicFlares { get; set; } = true;
    public bool LightRays { get; set; } = true;
    public bool OutlineEcho { get; set; } = true;
    public bool SuperSlowMotion { get; set; } = true;
    public bool VideoCall { get; set; }
    public bool SkyReplacement { get; set; }

    public bool AutomaticPacing { get; set; } = true;
    public bool BeatPunch { get; set; } = true;
    public bool CameraDrift { get; set; } = true;
    public bool ImpactRecoil { get; set; } = true;
    public bool SpeedRamps { get; set; } = true;
    public bool MotionEcho { get; set; } = true;
    public bool HighlightBloom { get; set; } = true;
    public bool RgbSplit { get; set; } = true;
    public bool FreezeAccents { get; set; } = true;
    public bool SmartFraming { get; set; } = true;
    public bool ActionSync { get; set; } = true;
    public bool MotionMatching { get; set; } = true;
    public bool ColorPolish { get; set; } = true;
    public int? PreviewSeconds { get; set; }
    public int? RandomSeed { get; set; }
    public string Layout { get; set; } = "full-screen";
    public string[] LayoutModes { get; set; } = [];
    public bool UseVerticalVideosOnly { get; set; }
    public string SelectionMode { get; set; } = "face";
    public string SegmentMode { get; set; } = "exclude";
    public int[] SegmentTagIds { get; set; } = [];
    public bool KeepFaceCentered { get; set; } = true;
    public bool MatchSelectedPerformers { get; set; } = true;
    public double FaceSimilarityThreshold { get; set; } = 0.55;
    public bool MirrorRepeatedSource { get; set; } = true;
    public bool SampledClipsProgress { get; set; } = true;
    public double MinimumTimestampSeconds { get; set; }
    public double EndBufferSeconds { get; set; }
    public bool CycleLongerClipIntoSegments { get; set; } = true;
    public double RotatedClipLengthSeconds { get; set; } = 30;
    public string BeatsPerBar { get; set; } = "auto";
    public string Style { get; set; } = "rhythmic-polish";
    public string SourceAudio { get; set; } = "mixed";
    public double PacingMin { get; set; } = 0.4;
    public double PacingMax { get; set; } = 0.7;
    public double BeatAdherence { get; set; } = 0.95;
    public double MinClipSeconds { get; set; } = 1.0;
    public double MaxClipSeconds { get; set; } = 5.0;
    public double SourceDiversity { get; set; } = 0.8;
    public string[] TransitionFamilies { get; set; } = ["cut", "dissolve"];
    public double TransitionIntensityMin { get; set; } = 0.15;
    public double TransitionIntensityMax { get; set; } = 0.35;
    public double MotionIntensityMin { get; set; } = 0.15;
    public double MotionIntensityMax { get; set; } = 0.35;
    public double FlashIntensityMin { get; set; }
    public double FlashIntensityMax { get; set; }
    public double GlitchIntensityMin { get; set; }
    public double GlitchIntensityMax { get; set; }
    public string ColorTreatment { get; set; } = "natural";
    public double? SongTrimStart { get; set; }
    public double? SongTrimEnd { get; set; }
    public int? OutputFps { get; set; }
    public string OutputCodec { get; set; } = "av1";
    public bool ReencodeIncompatibleContainers { get; set; } = true;
    public bool SaveProject { get; set; }
    public bool SaveShotcutProject { get; set; }
    public bool ScanToCove { get; set; } = true;
    public bool KeepPerformers { get; set; } = true;
    public bool KeepTags { get; set; } = true;
    public bool AddPmvTag { get; set; } = true;
    public bool AddAutoPmvTag { get; set; } = true;
}

public sealed class SourceScope
{
    public string EntityType { get; set; } = "video";
    public List<int> EntityIds { get; set; } = [];
    public bool IncludeChildStudios { get; set; }
    public JsonElement? VideoFilter { get; set; }
    public JsonElement? VideoFilterExpression { get; set; }
    public string? FindQuery { get; set; }
}

public sealed class AudioSelection
{
    public string Kind { get; set; } = "cove";
    public int? CoveAudioId { get; set; }
    public int? CoveVideoId { get; set; }
    public string? Path { get; set; }
    public string? Url { get; set; }
    public string? UploadId { get; set; }
}

public sealed class PmvRequest
{
    public string? SubmissionId { get; set; }
    public string? Name { get; set; }
    public List<PmvVariant>? Orders { get; set; }
    [System.Text.Json.Serialization.JsonIgnore]
    public long OrderNumber { get; set; }
    [System.Text.Json.Serialization.JsonIgnore]
    public int VariantIndex { get; set; } = 1;
    public SourceScope Scope { get; set; } = new();
    public AudioSelection Audio { get; set; } = new();
    public PmvOptions? Options { get; set; }
    public List<int>? FacePerformerIds { get; set; }
}

public sealed class PmvVariant
{
    public string Name { get; set; } = "";
    public AudioSelection Audio { get; set; } = new();
    public PmvOptions Options { get; set; } = new();
    public List<int>? FacePerformerIds { get; set; }
}

public sealed record SourceVideo(int Id, string Path, double Duration, int Width, int Height, double Fps,
    int? StudioId, string? StudioName, int[] PerformerIds, string[] PerformerNames, IReadOnlyList<SourceSegment> Segments,
    IReadOnlyList<SourceRange> SavedRanges, IReadOnlyList<SourceSegment>? AllowedSegments = null);
public sealed record SourceSegment(int Id, double Start, double End, int? TagId, string? TagName);
public sealed record SourceRange(double Start, double End);
public sealed record ScopeResult(IReadOnlyList<SourceVideo> Videos, IReadOnlyList<string> Exclusions,
    string? LaunchName, string LaunchKind);

public sealed record CompanionJob(string Id, string State, double Progress, string? Message,
    string? OutputPath, int[]? UsedVideoIds, int[]? UsedSegmentIds, string? Error,
    int[]? MatchedPerformerIds = null, IReadOnlyList<CompanionLogEvent>? Events = null);
public sealed record CompanionLogEvent(long Sequence, string Level, string Message);
public sealed record FaceReference(int PerformerId, string ReferenceId, string? PerformerName = null);
public sealed record FaceObservation(int PerformerId, double Time, double Center, double Width, double Score);
