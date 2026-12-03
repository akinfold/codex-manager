from django.urls import path

from . import browser_views, first_run, views
from .admin import site

urlpatterns = [
    path("", views.projects, name="projects"),
    path("setup/", first_run.setup, name="first-run"),
    path("sign-in/", views.RegistryLogin.as_view(), name="login"),
    path("sign-out/", views.RegistryLogout.as_view(), name="logout"),
    path("new-project/", views.new_project, name="project-new"),
    path("projects/<slug:slug>/", views.project_detail, name="project"),
    path("projects/<slug:slug>/notes/", views.project_notes, name="project-notes"),
    path("projects/<slug:slug>/files/", views.project_files, name="project-files"),
    path("projects/<slug:slug>/download/", views.download, name="project-download"),
    path("projects/<slug:slug>/archive/", views.archive_project, name="project-archive"),
    path("projects/<slug:slug>/restore/", views.restore_project, name="project-restore"),
    path("projects/<slug:slug>/assets/", views.assets, name="project-assets"),
    path("projects/<slug:slug>/environments/", views.environments, name="project-environments"),
    path("projects/<slug:slug>/environments/agent-policy/", views.environment_agent_policy, name="environment-agent-policy"),
    path("projects/<slug:slug>/environments/create/", views.environment_create, name="environment-create"),
    path("projects/<slug:slug>/environments/<uuid:environment_id>/delete/", views.environment_delete, name="environment-delete"),
    path("projects/<slug:slug>/secrets/", views.project_secrets, name="project-secrets"),
    path("projects/<slug:slug>/secrets/diagnostics/create/", views.diagnostic_create, name="diagnostic-create"),
    path("projects/<slug:slug>/secrets/<uuid:grant_id>/revoke/", views.secret_revoke, name="secret-revoke"),
    path("projects/<slug:slug>/browser/", browser_views.overview, name="project-browser"),
    path("projects/<slug:slug>/browser/enable/", browser_views.enable, name="browser-enable"),
    path("projects/<slug:slug>/browser/pause/", browser_views.pause, name="browser-pause"),
    path("projects/<slug:slug>/browser/<uuid:request_id>/", browser_views.task, name="browser-task"),
    path("projects/<slug:slug>/browser/<uuid:request_id>/claim/", browser_views.claim, name="browser-claim"),
    path("projects/<slug:slug>/browser/<uuid:request_id>/return/", browser_views.return_control, name="browser-return"),
    path("projects/<slug:slug>/browser/<uuid:request_id>/cancel/", browser_views.cancel, name="browser-cancel"),
    path("projects/<slug:slug>/browser/<uuid:request_id>/reconcile/", browser_views.reconcile, name="browser-reconcile"),
    path("tasks/", views.tasks, name="tasks"),
    path("tasks/<uuid:job_id>/", views.task, name="task"),
    path("tasks/<uuid:job_id>/retry/", views.retry_task, name="task-retry"),
    path("tasks/<uuid:job_id>/recheck/", views.repository_recheck, name="repository-recheck"),
    path("connections/", views.connections, name="connections"),
    path("admin/", site.urls),
]

handler400 = views.bad_request
handler403 = views.forbidden
handler404 = views.not_found
handler500 = views.server_error
