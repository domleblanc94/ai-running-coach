"""Build an allowlisted public source tree; never copy personal runtime state."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import zipfile

SOURCE_FILES=["session_review.py","garmin_fit.py","activity_details.py","coaching_mode.py","coach_chat_service.py","coach_mcp.py","training_phases.py","coaching_detail.py","session_instructions.py","race_elevation.py","race_gpx.py","race_planner.py","race_exports.py","build_demo_site.py","demo_data.py","sports.py","source_policy.py","import_activities.py","ai_coach.py","planning_engine.py","training_calendar.py","model_provider.py","migrate_plan.py","database_manager.py","garmin_sync.py","garmin_personal_api.py","workout_schema.py","parse_coach_output.py","cron_daily_update.py","generate_dashboard.py","dashboard_template.py","dashboard_panels.py","publish_if_ready.py","health_status.py","coach_checkin.py","coaching_eval.py","eval_cases.json","setup_coach.py","run_offline_tests.py","README.md","requirements.txt","pyproject.toml",".env.example",".gitignore","prepare_release.py"]

# Explicit source-only Milestone 2 package allowlist; no runtime state.
SOURCE_FILES += ["multisport_coach/__init__.py", "multisport_coach/domain.py", "multisport_coach/application.py", "multisport_coach/adapters.py", "multisport_coach/storage/__init__.py", "multisport_coach/storage/database.py", "multisport_coach/migration.py", "multisport_coach/backup.py", "multisport_coach/projections.py"]

# Explicit M3 source allowlist; credentials and runtime state remain excluded.
SOURCE_FILES += ["multisport_coach/ingestion_contracts.py", "multisport_coach/detail_queries.py", "multisport_coach/storage/schema_v2.py", "multisport_coach/storage/ingestion_repository.py", "multisport_coach/ingestion/__init__.py", "multisport_coach/ingestion/provider.py", "multisport_coach/ingestion/normalizer.py", "multisport_coach/ingestion/worker.py"]

# Explicit M4 source allowlist; private evidence and response data are not packaged.
SOURCE_FILES += ["multisport_coach/profile_contracts.py", "multisport_coach/coaching_contracts.py", "multisport_coach/evidence.py", "multisport_coach/coaching_provider.py", "multisport_coach/coaching_service.py", "multisport_coach/storage/schema_v3.py", "multisport_coach/storage/coaching_repository.py", "multisport_coach/storage/coaching_records.py"]

# Explicit M5 source allowlist; history remains private canonical data.
SOURCE_FILES += ["multisport_coach/training_contracts.py", "multisport_coach/training_outcomes.py", "multisport_coach/training_queries.py", "multisport_coach/training_metrics.py", "multisport_coach/storage/schema_v4.py", "multisport_coach/storage/training_repository.py", "multisport_coach/storage/training_claims.py"]

# Explicit M6 source allowlist; private course blobs and saved evidence remain excluded.
SOURCE_FILES += ["multisport_coach/race_contracts.py", "multisport_coach/race_course.py", "multisport_coach/race_queries.py", "multisport_coach/race_service.py", "multisport_coach/elevation_worker.py", "multisport_coach/export_service.py", "multisport_coach/storage/schema_v5.py", "multisport_coach/storage/race_artifacts.py", "multisport_coach/storage/race_repository.py"]


# Explicit canonical host source allowlist; no credentials, jobs or artifact stores.
SOURCE_FILES += ["multisport_coach/__main__.py", "multisport_coach/host_runtime.py", "multisport_coach/host_jobs.py", "multisport_coach/host_config.py", "multisport_coach/host_secrets.py", "multisport_coach/host_transport.py", "multisport_coach/host_queries.py", "multisport_coach/host_views.py", "multisport_coach/host_setup.py", "multisport_coach/canonical_mcp.py", "multisport_coach/canonical_relay.py", "multisport_coach/canonical_exports.py", "multisport_coach/web_assets/index.html", "multisport_coach/web_assets/app.js", "multisport_coach/web_assets/styles.css", "multisport_coach/web_assets/course-map.js", "multisport_coach/web_assets/leaflet/leaflet.js", "multisport_coach/web_assets/leaflet/leaflet.css", "multisport_coach/web_assets/leaflet/LICENSE", "multisport_coach/web_assets/leaflet/sources.json", "multisport_coach/production_migration.py", "multisport_coach/activity_coaching.py", "scripts/check_installed_artifact.py", "scripts/check_wheel_privacy.py"]


def build_release(source,output,create_archive=True):
    source=Path(source).resolve();output=Path(output).resolve()
    if output==source or source in output.parents and output.relative_to(source).parts[0] not in {"release","dist"}:
        raise ValueError("Use a separate output directory, or release/ inside this checkout")
    archive=output.parent/(output.name+".zip")
    if create_archive and archive.exists():raise ValueError("Archive already exists; choose a new output name")
    output.mkdir(parents=True,exist_ok=True)
    if any(output.iterdir()):raise ValueError("Release output must be empty; choose a new directory")
    paths=list(SOURCE_FILES)
    paths.extend("dashboard_assets/"+name for name in ["calendar-layout.js","chart-LICENSE.md","chart.js","fa-brands-400.woff2","fa-regular-400.woff2","fa-solid-900.woff2","fontawesome-LICENSE.txt","fontawesome.css","marked-LICENSE.md","marked.js","purify-LICENSE.txt","purify.js","sources.json","tailwind-LICENSE.txt","tailwind.js","workout-fit.js","workout-ui.js"])
    paths.extend(["examples/athlete.template.md","examples/activities.csv","examples/activities.json","docs/THIRD_PARTY.md","docs/RELEASE_REVIEW.md","docs/STANDALONE.md","docs/LEGACY_STANDALONE.md","docs/LEGACY_README.md","docs/MIGRATION.md","docs/CONNECTOR_UPGRADE.md","docs/RACE_PLANNING.md","docs/ADVANCED_PLANNING.md","docs/CHAT_WITH_COACH.md",".github/workflows/offline-tests.yml",".github/workflows/pages.yml"])
    paths.extend(str(p.relative_to(source)).replace("\\","/") for p in (source/"tests").glob("test_*.py") if p.is_file())
    paths.append("tests/test_training_chart.js")
    if (source/"LICENSE").is_file():paths.append("LICENSE")
    for name in sorted(set(paths)):
        origin=source/name
        if origin.is_symlink() or source not in origin.resolve().parents:
            raise ValueError("Release sources must be regular files within the checkout: "+name)
        if not origin.is_file():raise ValueError("Required release source missing: "+name)
        target=output/name;target.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(origin,target)
    manifest={"format":1,"release":"2.0.0rc6","license_status":"selected" if (output/"LICENSE").exists() else "pending maintainer decision","files":[{"path":name,"sha256":hashlib.sha256((output/name).read_bytes()).hexdigest()} for name in sorted(set(paths))]}
    (output/"release-manifest.json").write_text(json.dumps(manifest,indent=2)+"\n",encoding="utf-8")
    if not create_archive:return output
    with zipfile.ZipFile(archive,"w",zipfile.ZIP_DEFLATED) as z:
        for name in sorted(set(paths))+["release-manifest.json"]:z.write(output/name,output.name+"/"+name)
    return archive

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--output",type=Path,required=True);a=p.parse_args()
    print(build_release(Path(__file__).resolve().parent,a.output))
