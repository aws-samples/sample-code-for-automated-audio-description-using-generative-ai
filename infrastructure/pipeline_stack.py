"""CDK Stack for the DVI processing pipeline infrastructure.

Creates:
- S3 bucket for video storage and processing artifacts
- DynamoDB table for processing summaries
- FFmpeg Lambda layer (static binary via build-layer.sh, no Docker)
- All pipeline Lambda functions
- Step Functions state machine
"""
import os

from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    Size,
    Stack,
    aws_dynamodb as dynamodb,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_s3 as s3,
    aws_stepfunctions as sfn,
    aws_stepfunctions_tasks as tasks,
)
from constructs import Construct

BACKEND_LAMBDAS_DIR = os.path.join(os.path.dirname(__file__), "..", "backend", "lambdas")
FFMPEG_LAYER_DIR = os.path.join(os.path.dirname(__file__), "..", "backend", "layers", "ffmpeg")

# Default models and voice. Override with CDK context (-c pegasusModelId=...) or
# the matching environment variable at synth time.
# Pegasus 1.5 is cross-Region-inference only: the ID must be a geo/global profile.
DEFAULT_PEGASUS_MODEL_ID = "us.twelvelabs.pegasus-1-5-v1:0"
DEFAULT_CLAUDE_MODEL_ID = "us.anthropic.claude-sonnet-5-5"
# Sonnet 5.5 cannot disable thinking; "between_tools" + "low" is its lowest
# setting. Set claudeThinkingType=none and claudeEffort=none for Sonnet 4.5 or older.
DEFAULT_CLAUDE_THINKING_TYPE = "between_tools"
DEFAULT_CLAUDE_EFFORT = "low"
DEFAULT_POLLY_VOICE_ID = "Matthew"
DEFAULT_POLLY_ENGINE = "generative"
# Default narration language when an execution does not pass language_code.
DEFAULT_LANGUAGE_CODE = "en-US"

INFERENCE_PROFILE_PREFIXES = ("us.", "global.", "eu.", "apac.", "jp.", "au.", "ca.", "us-gov.")


def _base_model_id(model_id: str) -> str:
    """Strip a cross-Region inference profile prefix to get the foundation model ID."""
    for prefix in INFERENCE_PROFILE_PREFIXES:
        if model_id.startswith(prefix):
            return model_id[len(prefix):]
    return model_id


class PipelineStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # ======================== S3 BUCKET ========================
        self.bucket = s3.Bucket(
            self,
            "VideoBucket",
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            cors=[
                s3.CorsRule(
                    allowed_methods=[s3.HttpMethods.PUT, s3.HttpMethods.GET],
                    allowed_origins=["*"],
                    allowed_headers=["*"],
                    max_age=3600,
                )
            ],
        )

        # ======================== DYNAMODB TABLE ========================
        self.table = dynamodb.Table(
            self,
            "SummaryTable",
            partition_key=dynamodb.Attribute(
                name="video_id", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="execution_id", type=dynamodb.AttributeType.STRING
            ),
            removal_policy=RemovalPolicy.DESTROY,
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
        )

        # ======================== FFMPEG LAMBDA LAYER ========================
        # Built by running: backend/layers/ffmpeg/build-layer.sh
        ffmpeg_layer_path = os.path.join(FFMPEG_LAYER_DIR, "layer")
        if not os.path.isdir(ffmpeg_layer_path):
            raise RuntimeError(
                "FFmpeg layer not built. Run: bash backend/layers/ffmpeg/build-layer.sh"
            )

        self.ffmpeg_layer = lambda_.LayerVersion(
            self,
            "FfmpegLayer",
            description="FFmpeg static binary for video processing",
            code=lambda_.Code.from_asset(ffmpeg_layer_path),
            compatible_runtimes=[lambda_.Runtime.PYTHON_3_12],
            compatible_architectures=[lambda_.Architecture.X86_64],
        )

        # ======================== MODEL / VOICE CONFIG ========================
        # Every value can be overridden with `cdk deploy -c key=value` or an
        # environment variable of the same name as the Lambda env var.
        pegasus_model_id = self._config("pegasusModelId", "PEGASUS_MODEL_ID", DEFAULT_PEGASUS_MODEL_ID)
        claude_model_id = self._config("claudeModelId", "CLAUDE_MODEL_ID", DEFAULT_CLAUDE_MODEL_ID)
        claude_thinking_type = self._config("claudeThinkingType", "CLAUDE_THINKING_TYPE", DEFAULT_CLAUDE_THINKING_TYPE)
        claude_effort = self._config("claudeEffort", "CLAUDE_EFFORT", DEFAULT_CLAUDE_EFFORT)
        polly_voice_id = self._config("pollyVoiceId", "POLLY_VOICE_ID", DEFAULT_POLLY_VOICE_ID)
        polly_engine = self._config("pollyEngine", "POLLY_ENGINE", DEFAULT_POLLY_ENGINE)
        polly_language_code = self._config("pollyLanguageCode", "POLLY_LANGUAGE_CODE", "")
        default_language_code = self._config("defaultLanguageCode", "DEFAULT_LANGUAGE_CODE", DEFAULT_LANGUAGE_CODE)

        # ======================== IAM ROLE (shared) ========================
        lambda_role = iam.Role(
            self,
            "PipelineLambdaRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"
                ),
            ],
        )

        # S3 access
        self.bucket.grant_read_write(lambda_role)

        # Transcribe access (StartTranscriptionJob does not support resource-level permissions)
        lambda_role.add_to_policy(
            iam.PolicyStatement(
                actions=[
                    "transcribe:StartTranscriptionJob",
                    "transcribe:GetTranscriptionJob",
                ],
                resources=["*"],
            )
        )

        # Bedrock access (scoped to the configured model inference profiles and
        # their underlying foundation models). Cross-Region inference profiles
        # route to other Regions, hence the "*" Region on the foundation-model
        # ARNs. Both geo ("us.") and "global." profiles are allowed so the model
        # ID can be switched via context without an IAM change.
        bedrock_resources = []
        for model_id in (pegasus_model_id, claude_model_id):
            base_id = _base_model_id(model_id)
            configured_prefix = model_id[: -len(base_id) - 1] if model_id != base_id else "us"
            for prefix in sorted({configured_prefix, "global"}):
                bedrock_resources.append(
                    f"arn:aws:bedrock:{self.region}:{self.account}:inference-profile/{prefix}.{base_id}"
                )
            bedrock_resources.append(f"arn:aws:bedrock:*::foundation-model/{base_id}")
        lambda_role.add_to_policy(
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel"],
                resources=bedrock_resources,
            )
        )

        # Polly access
        lambda_role.add_to_policy(
            iam.PolicyStatement(
                actions=["polly:SynthesizeSpeech"],
                resources=["*"],  # Polly does not support resource-level permissions
            )
        )

        # DynamoDB access
        self.table.grant_write_data(lambda_role)

        # ======================== LAMBDA FUNCTIONS ========================
        common_env = {
            "BUCKET_NAME": self.bucket.bucket_name,
        }

        # Validation (uses FFmpeg for duration probe)
        self.validate_input_fn = self._create_lambda(
            "ValidateInput", "validate_input", lambda_role,
            {**common_env, "DEFAULT_LANGUAGE_CODE": default_language_code,
             "DEFAULT_VOICE_ID": polly_voice_id},
            ffmpeg=True, memory=1024, timeout=120,
        )

        # Transcription and silence detection
        self.transcribe_video_fn = self._create_lambda(
            "TranscribeVideo", "transcribe_video", lambda_role,
            {**common_env, "DEFAULT_LANGUAGE_CODE": default_language_code},
            timeout=900,
        )

        self.silence_detection_fn = self._create_lambda(
            "SilenceDetection", "silence_detection", lambda_role, common_env,
        )

        # Segment extraction and analysis
        self.extract_silence_segments_fn = self._create_lambda(
            "ExtractSilenceSegments", "extract_silence_segments", lambda_role,
            {**common_env, "CONTEXT_PAD_BEFORE": "5.0", "CONTEXT_PAD_AFTER": "2.0"},
            ffmpeg=True, memory=3008, timeout=900, ephemeral_storage=10240,
        )

        self.analyze_silence_segment_fn = self._create_lambda(
            "AnalyzeSilenceSegment", "analyze_silence_segment", lambda_role,
            {**common_env, "PEGASUS_MODEL_ID": pegasus_model_id},
        )

        # DVI generation and synthesis
        self.generate_dvi_fn = self._create_lambda(
            "GenerateDVI", "generate_dvi", lambda_role,
            {**common_env, "CLAUDE_MODEL_ID": claude_model_id,
             "CLAUDE_THINKING_TYPE": claude_thinking_type,
             "CLAUDE_EFFORT": claude_effort},
        )

        self.synthesize_audio_fn = self._create_lambda(
            "SynthesizeAudio", "synthesize_audio", lambda_role,
            {**common_env, "POLLY_VOICE_ID": polly_voice_id,
             "POLLY_ENGINE": polly_engine,
             "POLLY_LANGUAGE_CODE": polly_language_code},
            pip_install=True,
        )

        # Final mix and summary
        self.mix_audio_tracks_fn = self._create_lambda(
            "MixAudioTracks", "mix_audio_tracks", lambda_role, common_env,
            ffmpeg=True, memory=3008, timeout=900, ephemeral_storage=10240,
        )

        self.record_execution_summary_fn = self._create_lambda(
            "RecordExecutionSummary", "record_execution_summary", lambda_role,
            {**common_env, "TABLE_NAME": self.table.table_name},
        )

        self.generate_summary_report_fn = self._create_lambda(
            "GenerateSummaryReport", "generate_summary_report", lambda_role, common_env,
        )

        # ======================== STEP FUNCTIONS ========================
        sf_role = iam.Role(
            self,
            "StepFunctionsRole",
            assumed_by=iam.ServicePrincipal("states.amazonaws.com"),
        )

        all_lambda_arns = [
            self.validate_input_fn.function_arn,
            self.transcribe_video_fn.function_arn,
            self.silence_detection_fn.function_arn,
            self.extract_silence_segments_fn.function_arn,
            self.analyze_silence_segment_fn.function_arn,
            self.generate_dvi_fn.function_arn,
            self.synthesize_audio_fn.function_arn,
            self.mix_audio_tracks_fn.function_arn,
            self.record_execution_summary_fn.function_arn,
            self.generate_summary_report_fn.function_arn,
        ]
        sf_role.add_to_policy(
            iam.PolicyStatement(
                actions=["lambda:InvokeFunction"],
                resources=all_lambda_arns,
            )
        )

        # Build pipeline chain
        def invoke_step(name, fn):
            return tasks.LambdaInvoke(
                self,
                name,
                lambda_function=fn,
                payload=sfn.TaskInput.from_object({
                    "video_id": sfn.JsonPath.string_at("$.video_id"),
                    "bucket": sfn.JsonPath.string_at("$.bucket"),
                    "min_silence_duration": sfn.JsonPath.number_at("$.min_silence_duration"),
                    "language": sfn.JsonPath.object_at("$.language"),
                }),
                result_path=f"$.{name.lower().replace(' ', '_')}_result",
                retry_on_service_exceptions=True,
            )

        # Transcribe uses a wait loop (can take > 15 min for long videos)
        start_transcribe = tasks.LambdaInvoke(
            self,
            "StartTranscribe",
            lambda_function=self.transcribe_video_fn,
            payload=sfn.TaskInput.from_object({
                "video_id": sfn.JsonPath.string_at("$.video_id"),
                "bucket": sfn.JsonPath.string_at("$.bucket"),
                "language": sfn.JsonPath.object_at("$.language"),
            }),
            result_path="$.transcribe",
            result_selector={
                "video_id": sfn.JsonPath.string_at("$.Payload.video_id"),
                "bucket": sfn.JsonPath.string_at("$.Payload.bucket"),
                "job_name": sfn.JsonPath.string_at("$.Payload.transcribe_job_name"),
                "status": sfn.JsonPath.string_at("$.Payload.transcribe_status"),
            },
            retry_on_service_exceptions=True,
        )

        wait_30s = sfn.Wait(
            self, "WaitForTranscribe",
            time=sfn.WaitTime.duration(Duration.seconds(30)),
        )

        check_transcribe = tasks.LambdaInvoke(
            self,
            "CheckTranscribe",
            lambda_function=self.transcribe_video_fn,
            payload=sfn.TaskInput.from_object({
                "video_id": sfn.JsonPath.string_at("$.transcribe.video_id"),
                "bucket": sfn.JsonPath.string_at("$.transcribe.bucket"),
                "transcribe_job_name": sfn.JsonPath.string_at("$.transcribe.job_name"),
            }),
            result_path="$.transcribe",
            result_selector={
                "video_id": sfn.JsonPath.string_at("$.Payload.video_id"),
                "bucket": sfn.JsonPath.string_at("$.Payload.bucket"),
                "job_name": sfn.JsonPath.string_at("$.Payload.transcribe_job_name"),
                "status": sfn.JsonPath.string_at("$.Payload.transcribe_status"),
            },
            retry_on_service_exceptions=True,
        )

        # Post-transcribe pipeline steps
        detect_silences = invoke_step("DetectSilences", self.silence_detection_fn)
        extract_segments = invoke_step("ExtractSegments", self.extract_silence_segments_fn)
        analyze_segments = invoke_step("AnalyzeSegments", self.analyze_silence_segment_fn)
        generate_dvi = invoke_step("GenerateDVI", self.generate_dvi_fn)
        synthesize_audio = invoke_step("SynthesizeAudio", self.synthesize_audio_fn)
        mix_audio = invoke_step("MixAudioTracks", self.mix_audio_tracks_fn)
        record_summary = invoke_step("RecordExecutionSummary", self.record_execution_summary_fn)
        generate_report = invoke_step("GenerateSummaryReport", self.generate_summary_report_fn)

        # Chain the post-transcribe steps
        post_transcribe = (
            detect_silences
            .next(extract_segments)
            .next(analyze_segments)
            .next(generate_dvi)
            .next(synthesize_audio)
            .next(mix_audio)
            .next(record_summary)
            .next(generate_report)
        )

        # Transcribe polling loop
        is_done = sfn.Choice(self, "TranscribeDone")
        is_done.when(
            sfn.Condition.string_equals("$.transcribe.status", "COMPLETED"),
            post_transcribe,
        ).otherwise(wait_30s)

        wait_30s.next(check_transcribe).next(is_done)

        # ValidateInput receives the whole execution input so the optional
        # language_code / voice_id fields can be absent (a JSONPath reference
        # to a missing field fails the state). It returns the resolved
        # settings, which ResolveLanguage copies to $.language for every later
        # step. The result path stays "validateinput_result" because the
        # dashboard cost report reads duration_seconds from it.
        validate_input = tasks.LambdaInvoke(
            self,
            "ValidateInput",
            lambda_function=self.validate_input_fn,
            payload=sfn.TaskInput.from_json_path_at("$"),
            result_path="$.validateinput_result",
            retry_on_service_exceptions=True,
        )
        resolve_language = sfn.Pass(
            self,
            "ResolveLanguage",
            input_path="$.validateinput_result.Payload.language",
            result_path="$.language",
        )

        # Full pipeline
        chain = (
            validate_input
            .next(resolve_language)
            .next(start_transcribe)
            .next(is_done)
        )

        self.state_machine = sfn.StateMachine(
            self,
            "DviPipeline",
            state_machine_name="dvi-narration-pipeline",
            definition_body=sfn.DefinitionBody.from_chainable(chain),
            role=sf_role,
        )

        # ======================== OUTPUTS ========================
        CfnOutput(self, "BucketName", value=self.bucket.bucket_name)
        CfnOutput(self, "TableName", value=self.table.table_name)
        CfnOutput(self, "StateMachineArn", value=self.state_machine.state_machine_arn)
        CfnOutput(self, "PegasusModelId", value=pegasus_model_id)
        CfnOutput(self, "ClaudeModelId", value=claude_model_id)
        CfnOutput(self, "PollyVoice", value=f"{polly_voice_id} ({polly_engine})")
        CfnOutput(self, "DefaultLanguageCode", value=default_language_code)

    def _config(self, context_key, env_key, default):
        """Resolve a setting from CDK context, then the environment, then a default."""
        value = self.node.try_get_context(context_key)
        if value is None or value == "":
            value = os.environ.get(env_key, "")
        return str(value) if value not in (None, "") else default

    def _create_lambda(
        self, id_suffix, lambda_dir, role, environment,
        ffmpeg=False, memory=512, timeout=300, bundling=False,
        ephemeral_storage=None, pip_install=False,
    ):
        """Create a Lambda function with common configuration."""
        layers = [self.ffmpeg_layer] if ffmpeg else []
        lambda_path = os.path.join(BACKEND_LAMBDAS_DIR, lambda_dir)

        if pip_install:
            # Install dependencies locally into the Lambda directory.
            # This works for pure-Python packages (no C extensions).
            import subprocess
            requirements_file = os.path.join(lambda_path, "requirements.txt")
            if os.path.exists(requirements_file):
                # Safe: build-time (cdk synth) dependency install with static args and a
                # repo-controlled requirements path — not runtime, no external/user input.
                subprocess.run(  # nosec B603
                    ["pip", "install", "-r", requirements_file,
                     "-t", lambda_path, "--quiet", "--upgrade"],
                    check=True,
                )

        code = lambda_.Code.from_asset(lambda_path)

        fn = lambda_.Function(
            self,
            f"{id_suffix}Function",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="lambda_function.lambda_handler",
            code=code,
            role=role,
            timeout=Duration.seconds(timeout),
            memory_size=memory,
            layers=layers,
            environment=environment,
            architecture=lambda_.Architecture.X86_64,
            ephemeral_storage_size=Size.mebibytes(ephemeral_storage) if ephemeral_storage else None,
        )

        return fn
