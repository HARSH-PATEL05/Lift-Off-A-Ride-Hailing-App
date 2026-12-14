from fastapi import Header, HTTPException, status
from supabase import create_client, Client

from app.core.config import settings


# Supabase client
supabase: Client = create_client(
    settings.SUPABASE_URL,
    settings.SUPABASE_KEY,
)


async def get_current_user(
    authorization: str | None = Header(default=None),
):
    """
    Extract the Supabase JWT from the Authorization header
    and verify the authenticated user with Supabase.

    This dependency is responsible only for authentication.
    It does not modify the local LiftOff user profile.
    """

    print("\n========== JWT AUTHENTICATION STARTED ==========")

    # Check Authorization header
    if authorization is None:
        print("❌ Authorization header missing")

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authorization header missing",
        )

    # Expected format:
    # Authorization: Bearer <JWT>
    if not authorization.startswith("Bearer "):
        print("❌ Invalid Authorization header format")

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authorization header format",
        )

    # Extract JWT
    token = authorization.replace("Bearer ", "", 1)

    if not token:
        print("❌ JWT token missing")

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="JWT token missing",
        )

    print("✅ JWT received")
    print(f"JWT length: {len(token)}")

    try:
        # Verify token with Supabase
        print("\n🔍 Verifying JWT with Supabase...")

        response = supabase.auth.get_user(token)

        user = response.user

        if user is None:
            print("❌ Supabase returned no user")

            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired JWT",
            )

        # ─── TEMPORARY DEBUG OUTPUT ───

        print("\n========== VERIFIED SUPABASE USER ==========")

        print(f"User ID: {user.id}")
        print(f"Email: {user.email}")
        print(f"Phone: {user.phone}")

        # Supabase may expose the timestamp at which the phone
        # number was confirmed. This is only authentication/debug
        # information here; local User.phone_verified is synchronized
        # by the profile/authentication flow.
        phone_confirmed_at = getattr(
            user,
            "phone_confirmed_at",
            None,
        )
        print(f"Phone confirmed at: {phone_confirmed_at}")

        print("\n---------- USER METADATA ----------")
        print(user.user_metadata)

        print("\n---------- APP METADATA ----------")
        print(user.app_metadata)

        print("\n---------- USER DETAILS ----------")
        print(user)

        print("\n===================================")

        # ─── TEMPORARY DEBUG OUTPUT END ───

        return user

    except HTTPException:
        raise

    except Exception as e:
        print("\n❌ JWT VERIFICATION ERROR")
        print(str(e))

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired authentication token",
        )


async def get_optional_current_user(
    authorization: str | None = Header(default=None),
):
    """
    Optional authentication: returns the Supabase user if a valid Bearer token
    is present, or None if the request is unauthenticated.
    """
    if authorization is None or not authorization.startswith("Bearer "):
        return None

    token = authorization.replace("Bearer ", "", 1).strip()
    if not token:
        return None

    try:
        response = supabase.auth.get_user(token)
        return response.user
    except Exception:
        return None

