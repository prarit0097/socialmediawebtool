from django.urls import path

from . import control_views, views

app_name = "scheduler"

urlpatterns = [
    path("control/", control_views.control_home, name="control_home"),
    path("control/sign-in/", control_views.control_login, name="control_login"),
    path("control/sign-out/", control_views.control_logout, name="control_logout"),
    path("control/workspaces/<int:pk>/", control_views.control_workspace, name="control_workspace"),
    path("control/profiles/<int:pk>/", control_views.control_target, name="control_target"),
    path("control/profiles/<int:pk>/schedule/", control_views.control_schedule, name="control_schedule"),
    path("control/queue/<int:pk>/cancel/", control_views.control_cancel, name="control_cancel"),
    path("", views.dashboard, name="dashboard"),
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout, name="logout"),
    path("targets/<int:pk>/", views.target_detail, name="target_detail"),
    path("media-proxy/<str:token>/<path:filename>/", views.media_proxy, name="media_proxy"),
    path("public-media/<uuid:public_key>/<path:filename>/", views.public_media, name="public_media"),
]
