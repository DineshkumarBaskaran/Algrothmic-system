from django.urls import path

from .views import RouteFuelPlanAPIView

urlpatterns = [
    path("route-fuel-plan/", RouteFuelPlanAPIView.as_view(), name="route-fuel-plan"),
]
