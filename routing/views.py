from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from .serializers import RouteFuelRequestSerializer
from .services import compute_fuel_plan


class RouteFuelPlanAPIView(APIView):
    def post(self, request):
        serializer = RouteFuelRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        start = serializer.validated_data["start"]
        finish = serializer.validated_data["finish"]

        try:
            data = compute_fuel_plan(start=start, finish=finish)
            return Response(data, status=status.HTTP_200_OK)
        except Exception as exc:
            return Response(
                {"error": "Unable to build route fuel plan", "details": str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )
