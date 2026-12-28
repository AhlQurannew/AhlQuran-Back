from typing import ClassVar
import logging
from typing import Literal
from datetime import timedelta
from zoneinfo import available_timezones

from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.account_lifecycle import ensure_school_active
from app.core.dependencies import get_current_user, require_admin
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    get_password_hash,
    is_password_hashed,
    burn_password_check,
    upgrade_password_if_needed,
    verify_password,
)
from app.db.session import get_db
from app.models.account_preference import AccountPreference
from app.models.admin import Admin
from app.models.guardian import Guardian
from app.models.president import President
from app.models.student import Student
from app.models.supervisor import Supervisor
from app.models.teacher import Teacher
from app.models.user import User, UserRoleEnum
from app.schemas.admin_settings import AdminContactEmailUpdate
from app.schemas.fields import PartialUpdate
from app.services.profile_images import (
    read_profile_image_upload,
    remove_profile_image,
    resolve_profile_image,
    store_account_profile_image,
)
from app.schemas.auth import (
    AdminLoginReq,
    IdentifierLoginRequest,
    LoginRequest,
    RefreshTokenRequest,
    RefreshTokenResponse,
    RegisterRequest,
    RegisterResponse,
    Token,
)


class SettingsProfilePatch(PartialUpdate):
    model_config = ConfigDict(extra="forbid")
    NOT_NULL: ClassVar[tuple[str, ...]] = ("firstname", "lastname", "school_name", "username")
    firstname: str | None = Field(default=None, min_length=1, max_length=50)
    lastname: str | None = Field(default=None, min_length=1, max_length=50)
    school_name: str | None = Field(default=None, min_length=1, max_length=100)
    phone_number: str | None = Field(default=None, max_length=20)
    contact_email: str | None = Field(default=None, max_length=255)
    job: str | None = Field(default=None, max_length=100)
    address: str | None = Field(default=None, max_length=255)
    username: str | None = Field(default=None, min_length=3, max_length=100)


class SettingsPreferencesPatch(PartialUpdate):
    model_config = ConfigDict(extra="forbid")
    NOT_NULL: ClassVar[tuple[str, ...]] = ("timezone", "reduce_motion")
    timezone: str | None = Field(default=None, max_length=64)
    reduce_motion: bool | None = None
    honorific: Literal["male", "female"] | None = None


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=8, max_length=128)

authRouter = APIRouter()
logger = logging.getLogger(__name__)


async def _load_settings_user(db: AsyncSession, user_id: int) -> User:
    result = await db.execute(
        select(User).options(
            selectinload(User.president),
            selectinload(User.supervisor).selectinload(Supervisor.president),
            selectinload(User.teacher).selectinload(Teacher.president),
            selectinload(User.guardian).selectinload(Guardian.students).selectinload(Student.user),
            selectinload(User.student),
        ).where(User.id == user_id).execution_options(populate_existing=True)
    )
    return result.scalar_one()


# ========== PRESIDENT REGISTRATION ==========
@authRouter.post("/president/register", response_model=RegisterResponse)
async def president_register(
    data: RegisterRequest, 
    response : Response,
    db: AsyncSession = Depends(get_db),
):

    result = await db.execute(
        select(User).where(func.lower(User.email) == str(data.email).strip().lower())
    )
    existing_user = result.scalar_one_or_none()
    
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email is already registered"
        )

    new_user = User(
        firstname=data.firstname,
        lastname=data.lastname,
        email=data.email,
        hashed_password=get_password_hash(data.password), 
        role=UserRoleEnum.PRESIDENT, 
        is_active=False
    )
    
    db.add(new_user)
    await db.flush()  # get the user.id without committing using the flush function
    
    # ========== STEP 3: Create President record ==========

    new_president = President(
        user_id=new_user.id,  # ← Link to the user we just created
        school_name=data.school_name,
        phone_number=data.phone_number,
        is_verified=False  # ← Not verified until admin approves
    )


    
    db.add(new_president)
    await db.commit()  # ← Commit both User and President
    await db.refresh(new_user)  # ← Refresh to get relationships loaded

    # ========== STEP 4: Return success message ==========

    return {
        "message": "Registration successful. Your account is pending administrator approval."
    }

# ========== PRESIDENT LOGIN ==========
@authRouter.post("/president/login", response_model=Token)
async def president_login(
    form_data: LoginRequest,
    response : Response,
    db: AsyncSession = Depends(get_db),
):

    # Find user by email AND role
    result = await db.execute(
        select(User).where(
            func.lower(User.email) == form_data.email.strip().lower(),
            User.role == UserRoleEnum.PRESIDENT
        )
    )
    user = result.scalar_one_or_none()
    # Each school's internal placeholder account (system.*@school.internal) is never a sign-in account.
    if user is not None and user.email.lower().endswith("@school.internal"):
        user = None
    
    if not user:
        burn_password_check(form_data.password)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    # Verify password (with backward compatibility for plain text)
    if not verify_password(form_data.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Upgrade password to bcrypt if it's still plain text
    await upgrade_password_if_needed(db, user, form_data.password)
    
    # Check if user is active (admin approved)
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is pending admin approval. Please wait for administrator to activate your account."
        )

    logger.info("President login succeeded for user_id=%s", user.id)

    # Create access token and refresh token
    token_data = {
        "email": user.email,
        "user_id": user.id,
        "role": user.role.value,
        "type": "user",
        "ver": user.auth_version
    }
    
    access_token = create_access_token(
        data=token_data,
        expires_delta=timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES) 
    )
    
    refresh_token = create_refresh_token(data=token_data)

    response.set_cookie(
        key="access_token",
        value=f"Bearer {access_token}",
        httponly=True,
        secure=not settings.DEBUG,
        samesite="lax",
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,  
    )
    
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "message": "president logged in!",
        "user": {
            "id": user.id,
            "email": user.email,
            "firstname": user.firstname,
            "lastname": user.lastname,
            "role": user.role.value,
            "is_active": user.is_active
        }
    }

# ========== SUPERVISOR LOGIN ==========
@authRouter.post("/supervisor/login", response_model=Token)
async def supervisor_login(
    form_data: LoginRequest,
    response : Response,
    db: AsyncSession = Depends(get_db),
):
    logger.info("Supervisor login attempt")

    # Find user by email AND role
    result = await db.execute(
        select(User).where(
            func.lower(User.email) == form_data.email.strip().lower(),
            User.role.in_((UserRoleEnum.SUPERVISOR, UserRoleEnum.CHIEF_SUPERVISOR)),
        )
    )
    user = result.scalar_one_or_none()

    if not user:
        burn_password_check(form_data.password)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Verify password using bcrypt (with backward compatibility for plain text)
    if not verify_password(form_data.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Upgrade password to bcrypt if it's still plain text
    await upgrade_password_if_needed(db, user, form_data.password)

    # Check if user is active
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is inactive. Please contact the administrator."
        )
    await ensure_school_active(db, user)

    access_token = create_access_token(
        data={
            "email": user.email,
            "user_id": user.id,
            "role": user.role.value,
            "type": "user",
            "ver": user.auth_version
        },
        expires_delta=timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    
    refresh_token = create_refresh_token(
        data={
            "email": user.email,
            "user_id": user.id,
            "role": user.role.value,
            "type": "user",
            "ver": user.auth_version
        }
    )

    response.set_cookie(
        key="access_token",
        value=f"Bearer {access_token}",
        httponly=True,  # Prevents JavaScript access
        secure=not settings.DEBUG,  # HTTPS only in production
        samesite="lax",  # CSRF protection
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )

    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "message": "supervisor has logged in!",
        "user": {
            "id": user.id,
            "email": user.email,
            "firstname": user.firstname,
            "lastname": user.lastname,
            "role": user.role.value,
            "is_active": user.is_active
        }
    }


# ========== TEACHER LOGIN ==========
@authRouter.post("/teacher/login", response_model=Token)
async def teacher_login(
    form_data: LoginRequest,
    response : Response,
    db: AsyncSession = Depends(get_db),
):
    logger.info("Teacher login attempt")

    # Email addresses are entered with inconsistent casing in practice; compare normalized values.
    normalized_email = str(form_data.email).strip().lower()
    result = await db.execute(
        select(User).where(
            func.lower(User.email) == normalized_email,
            User.role == UserRoleEnum.TEACHER
        )
    )
    user = result.scalar_one_or_none()

    if not user:
        burn_password_check(form_data.password)
        logger.info("Teacher login rejected: no matching teacher account")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Verify password using bcrypt (with backward compatibility for plain text)
    if not verify_password(form_data.password, user.hashed_password):
        logger.info("Teacher login rejected: password mismatch for user_id=%s", user.id)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Upgrade password to bcrypt if it's still plain text
    await upgrade_password_if_needed(db, user, form_data.password)

    # Check if user is active
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is inactive. Please contact the administrator."
        )
    await ensure_school_active(db, user)

    # Get teacher details
    teacher_result = await db.execute(
        select(Teacher).where(Teacher.user_id == user.id)
    )
    teacher = teacher_result.scalar_one_or_none()

    access_token = create_access_token(
        data={
            "email": user.email,
            "user_id": user.id,
            "role": user.role.value,
            "type": "user",
            "ver": user.auth_version
        },
        expires_delta=timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    
    refresh_token = create_refresh_token(
        data={
            "email": user.email,
            "user_id": user.id,
            "role": user.role.value,
            "type": "user",
            "ver": user.auth_version
        }
    )

    response.set_cookie(
        key="access_token",
        value=f"Bearer {access_token}",
        httponly=True,
        secure=not settings.DEBUG,
        samesite="lax",
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )

    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "message": "teacher logged in successfully!",
        "user": {
            "id": user.id,
            "email": user.email,
            "firstname": user.firstname,
            "lastname": user.lastname,
            "role": user.role.value,
            "is_active": user.is_active
        },
        "teacher": {
            "teacher_id": teacher.id if teacher else None,
            "first_name": user.firstname,
            "last_name": user.lastname,
            "riwaya": teacher.riwaya if teacher else None
        }
    }


# ========== STUDENT LOGIN ==========
@authRouter.post("/student/login", response_model=Token)
async def student_login(
    form_data: LoginRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(User).where(func.lower(User.email) == form_data.email.strip().lower(), User.role == UserRoleEnum.STUDENT))
    user = result.scalar_one_or_none()
    if user is None:
        burn_password_check(form_data.password)
    if user is None or not verify_password(form_data.password, user.hashed_password):
        raise HTTPException(status_code=401, detail="Invalid email or password", headers={"WWW-Authenticate": "Bearer"})
    await upgrade_password_if_needed(db, user, form_data.password)
    if not user.is_active:
        raise HTTPException(status_code=403, detail="Account is inactive. Please contact your school administrator.")
    await ensure_school_active(db, user)

    token_data = {"email": user.email, "user_id": user.id, "role": user.role.value, "type": "user", "ver": user.auth_version}
    access_token = create_access_token(token_data, expires_delta=timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES))
    refresh_token = create_refresh_token(data=token_data)
    response.set_cookie(key="access_token", value=f"Bearer {access_token}", httponly=True, secure=not settings.DEBUG, samesite="lax", max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60)
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "message": "student logged in",
        "user": {"id": user.id, "email": user.email, "firstname": user.firstname, "lastname": user.lastname, "role": user.role.value, "is_active": user.is_active},
    }


# ========== GUARDIAN LOGIN ==========
@authRouter.post("/guardian/login", response_model=Token)
async def guardian_login(
    form_data: IdentifierLoginRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    logger.info("Guardian login attempt")

    # Find user by email AND role
    identifier = form_data.email.strip().lower()
    result = await db.execute(
        select(User).where(
            func.lower(User.email) == identifier,
            User.role == UserRoleEnum.GUARDIAN
        )
    )
    user = result.scalar_one_or_none()

    if not user:
        burn_password_check(form_data.password)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Verify password using bcrypt (with backward compatibility for plain text)
    if not verify_password(form_data.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Upgrade password to bcrypt if it's still plain text
    await upgrade_password_if_needed(db, user, form_data.password)

    # Check if user is active
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is inactive. Please contact the administrator."
        )
    await ensure_school_active(db, user)

    # Get guardian details
    guardian_result = await db.execute(
        select(Guardian).where(Guardian.user_id == user.id)
    )
    guardian = guardian_result.scalar_one_or_none()

    access_token = create_access_token(
        data={
            "email": user.email,
            "user_id": user.id,
            "role": user.role.value,
            "type": "user",
            "ver": user.auth_version
        },
        expires_delta=timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    
    refresh_token = create_refresh_token(
        data={
            "email": user.email,
            "user_id": user.id,
            "role": user.role.value,
            "type": "user",
            "ver": user.auth_version
        }
    )

    response.set_cookie(
        key="access_token",
        value=f"Bearer {access_token}",
        httponly=True,
        secure=not settings.DEBUG,
        samesite="lax",
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )

    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "message": "guardian logged in successfully!",
        "user": {
            "id": user.id,
            "email": user.email,
            "firstname": user.firstname,
            "lastname": user.lastname,
            "role": user.role.value,
            "is_active": user.is_active
        },
        "guardian": {
            "guardian_id": guardian.id if guardian else None,
            "first_name": guardian.first_name if guardian else None,
            "last_name": guardian.last_name if guardian else None,
            "relationship": guardian.relationship_to_student if guardian else None
        } if guardian else None
    }


# ========== ADMIN LOGIN ==========
@authRouter.post("/admin/login", response_model=Token)
async def admin_login(
    form_data: AdminLoginReq,
    response : Response,
    db: AsyncSession = Depends(get_db)
):
    logger.info("Admin login attempt")
    login_user = form_data.user.strip()
    result = await db.execute(
        select(Admin).where(func.lower(Admin.user) == login_user.lower())
    )
    admin = result.scalar_one_or_none()
    
    if not admin:
        burn_password_check(form_data.password)
        logger.warning("Admin login rejected: account not found")
        if settings.APP_ENV == "development":
            logger.warning("Unmatched admin login identifier: %r", login_user)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    # Verify password
    if not verify_password(form_data.password, admin.password_hash):
        logger.warning("Admin login rejected: password mismatch for admin_id=%s", admin.id)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not is_password_hashed(admin.password_hash):
        admin.password_hash = get_password_hash(form_data.password)
        await db.commit()
    if not admin.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account is inactive")
    logger.info("Admin login succeeded: admin_id=%s", admin.id)
    
        #  if not admin.is_active:
        #   raise HTTPException(
        #   status_code=status.HTTP_403_FORBIDDEN,
        #   detail="Admin account is inactive. your request is under review."
        # )
    
    # Create access token
    access_token_expires = timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    token_data = {
        "sub": admin.user,
        "admin_id": admin.id,
        "role": "admin",
        "admin_role": admin.role or "admin",
        "type": "admin",
        "ver": admin.auth_version
    }
    
    access_token = create_access_token(
        data=token_data,
        expires_delta=access_token_expires
    )
    
    refresh_token = create_refresh_token(data=token_data)

    response.set_cookie(
        key="access_token",
        value=f"Bearer {access_token}",
        httponly=True,  # Prevents JavaScript access
        secure=not settings.DEBUG,  # HTTPS only in production
        samesite="lax",  # CSRF protection
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )

    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "message" : "you are logged in as an admin !",
        # Real account info (the login page used to invent one, labelled «المشرف العام»)
        "user": {
            "id": admin.id,
            "email": admin.email or admin.user,
            "firstname": admin.full_name or admin.user,
            "lastname": "",
            "role": "INSPECTOR" if admin.is_inspector else "ADMIN",
            "is_active": admin.is_active,
        },
    }



# ========== GET CURRENT USER INFO ==========
@authRouter.get("/me")
async def get_current_user_info(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if isinstance(current_user, Admin):
        return {
            "id": current_user.id,
            "email": current_user.email,
            "full_name": current_user.full_name,
            "role": "INSPECTOR" if current_user.is_inspector else "ADMIN",
            "is_active": current_user.is_active,
            "president": None,
        }
    # Explicit query: a lazy relationship load is not allowed in async code (it crashed with a 500).
    president = await db.scalar(select(President).where(President.user_id == current_user.id))
    return {
        "id": current_user.id,
        "email": current_user.email,
        "firstname": current_user.firstname,
        "lastname": current_user.lastname,
        "role": current_user.role.value,
        "is_active": current_user.is_active,
        # Include president info if available
        "president": {
            "school_name": president.school_name,
            "phone_number": president.phone_number,
            "isVerified": president.is_verified
        } if president else None
    }


# ========== GET CURRENT ADMIN INFO ==========
@authRouter.get("/admin/me")
async def get_current_admin_info(
    current_admin = Depends(require_admin)
):
    logger.info("Current administrator requested")

    return {
        "id": current_admin.id,
        "username": current_admin.user,
        "full_name": current_admin.full_name,
        "role": "INSPECTOR" if current_admin.is_inspector else "ADMIN",
        "type": "admin",
        "is_main": not current_admin.is_inspector and current_admin.created_by_id is None,
    }



# ========== REFRESH TOKEN ==========
@authRouter.post("/token/refresh", response_model=RefreshTokenResponse)
async def refresh_token(
    refresh_request: RefreshTokenRequest,
    db: AsyncSession = Depends(get_db)
):
    """
    Refresh access token using a valid refresh token.
    Returns a new access token without requiring re-login.
    """
    # Decode and validate refresh token
    payload = decode_token(refresh_request.refresh_token)
    
    if not payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    # Verify token type
    if payload.get("type") != "refresh":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token type",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    # Check if it's an admin token
    if payload.get("type") == "refresh" and payload.get("role") == "admin":
        # Admin token refresh
        admin_id = payload.get("admin_id")
        if not admin_id:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token payload",
            )
        
        # Verify admin still exists
        result = await db.execute(
            select(Admin).where(Admin.id == admin_id)
        )
        admin = result.scalar_one_or_none()
        
        if not admin:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Admin not found",
            )

        if payload.get("ver", 0) != admin.auth_version or not admin.is_active:
            raise HTTPException(status_code=401, detail="Session expired; sign in again")
        
        # Create new access token
        new_access_token = create_access_token(
            data={
                "sub": admin.user,
                "admin_id": admin.id,
                "role": "admin",
                "admin_role": admin.role or "admin",
                "type": "admin",
                "ver": admin.auth_version,
            },
            expires_delta=timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
        )
        
        return {
            "access_token": new_access_token,
            "token_type": "bearer"
        }
    
    # Regular user token refresh
    user_id = payload.get("user_id")
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token payload",
        )
    
    # Verify user still exists and is active
    result = await db.execute(
        select(User).where(User.id == user_id)
    )
    user = result.scalar_one_or_none()
    
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
        )

    if payload.get("ver", 0) != user.auth_version:
        raise HTTPException(status_code=401, detail="Session expired; sign in again")
    
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is inactive",
        )
    await ensure_school_active(db, user)
    
    # Create new access token with same data as original
    new_access_token = create_access_token(
        data={
            "email": user.email,
            "user_id": user.id,
            "role": user.role.value,
            "type": "user",
            "ver": user.auth_version,
        },
        expires_delta=timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    )
    
    return {
        "access_token": new_access_token,
        "token_type": "bearer"
    }


def _account_preference_query(account):
    return AccountPreference.user_id == account.id if isinstance(account, User) else AccountPreference.admin_id == account.id


async def _get_account_preferences(db: AsyncSession, account: User | Admin) -> AccountPreference | None:
    result = await db.execute(select(AccountPreference).where(_account_preference_query(account)))
    return result.scalar_one_or_none()


def _profile_payload(account: User | Admin) -> dict:
    if isinstance(account, Admin):
        return {
            "username": account.user,
            "email": account.email,
            "email_verified": account.email_verified_at is not None,
        }

    profile = {
        "firstname": account.firstname,
        "lastname": account.lastname,
        "login_email": account.email,
        "is_active": account.is_active,
    }
    if account.role == UserRoleEnum.PRESIDENT:
        president = account.president
        profile.update({
            "school_name": president.school_name if president else None,
            "phone_number": president.phone_number if president else None,
            "is_verified": president.is_verified if president else False,
        })
    elif account.role in (UserRoleEnum.SUPERVISOR, UserRoleEnum.CHIEF_SUPERVISOR):
        profile["school_name"] = account.supervisor.president.school_name if account.supervisor and account.supervisor.president else None
    elif account.role == UserRoleEnum.TEACHER:
        teacher = account.teacher
        profile.update({
            "riwaya": teacher.riwaya if teacher else None,
            "hire_date": teacher.hire_date.isoformat() if teacher and teacher.hire_date else None,
            "school_name": teacher.president.school_name if teacher and teacher.president else None,
        })
    elif account.role == UserRoleEnum.GUARDIAN:
        guardian = account.guardian
        profile.update({
            "phone_number": guardian.phone_number if guardian else None,
            "contact_email": guardian.email if guardian else None,
            "job": guardian.job if guardian else None,
            "address": guardian.address if guardian else None,
            "relationship": guardian.relationship_to_student if guardian else None,
            "date_of_birth": guardian.date_of_birth if guardian else None,
            "linked_students": [
                {"id": student.id, "name": f"{student.user.firstname} {student.user.lastname}"}
                for student in guardian.students
                if student.user
            ] if guardian else [],
        })
    elif account.role == UserRoleEnum.STUDENT:
        student = account.student
        profile.update({
            "school_name": student.school_name if student else None,
            "academic_level": student.academic_level if student else None,
            "grade": student.grade if student else None,
            "enrollment_date": student.enrollment_date.isoformat() if student and student.enrollment_date else None,
        })
    return profile


@authRouter.get("/settings")
async def get_account_settings(
    account=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if isinstance(account, User):
        account = await _load_settings_user(db, account.id)
    preference = await _get_account_preferences(db, account)
    return {
        "role": "ADMIN" if isinstance(account, Admin) else account.role.value,
        "profile": _profile_payload(account),
        "preferences": {
            "timezone": preference.timezone if preference else "Africa/Algiers",
            "reduce_motion": preference.reduce_motion if preference else False,
            # Administrators and inspectors are always addressed as « سيدي ».
            "honorific": "male" if isinstance(account, Admin) else (preference.honorific if preference else None),
        },
        "has_photo": bool(preference and preference.profile_image),
    }


@authRouter.patch("/settings/email")
async def update_admin_contact_email(
    request: AdminContactEmailUpdate,
    account=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if not isinstance(account, Admin):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Administrator access required")

    locked_result = await db.execute(
        select(Admin).where(Admin.id == account.id).with_for_update()
    )
    account = locked_result.scalar_one()
    if not verify_password(request.current_password, account.password_hash):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Current password is incorrect")

    new_email = str(request.email).strip().lower()
    duplicate_result = await db.execute(
        select(Admin.id).where(
            func.lower(Admin.email) == new_email,
            Admin.id != account.id,
        )
    )
    if duplicate_result.scalar_one_or_none() is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This email is already in use")

    if account.email and account.email.lower() == new_email:
        return {
            "detail": "Contact email is unchanged",
            "email": account.email,
            "email_verified": account.email_verified_at is not None,
        }

    account.email = new_email
    account.email_verified_at = None
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This email is already in use") from exc

    return {
        "detail": "Contact email saved without verification",
        "email": account.email,
        "email_verified": False,
    }


@authRouter.patch("/settings/profile")
async def update_account_profile(
    changes: SettingsProfilePatch,
    account=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if isinstance(account, User):
        account = await _load_settings_user(db, account.id)

    values = changes.model_dump(exclude_unset=True)
    for field in ("firstname", "lastname", "school_name", "username"):
        if field in values and values[field] is not None:
            values[field] = values[field].strip()
            if not values[field]:
                raise HTTPException(status_code=422, detail=f"{field} cannot be blank")
    if isinstance(account, Admin):
        if set(values) - {"username"}:
            raise HTTPException(status_code=403, detail="Only the administrator username can be changed here")
        if "username" in values:
            # Sign-in matches usernames case-insensitively: "Admin" next to "admin" would make the
            # login lookup ambiguous and lock the other administrator out, so compare the same way.
            duplicate = await db.execute(
                select(Admin.id).where(func.lower(Admin.user) == values["username"].lower(), Admin.id != account.id).limit(1)
            )
            if duplicate.scalar_one_or_none() is not None:
                raise HTTPException(status_code=409, detail="Username is already in use")
            account.user = values["username"].strip()
    else:
        role = account.role
        fields = {"firstname", "lastname"}
        if role == UserRoleEnum.PRESIDENT:
            fields |= {"school_name", "phone_number"}
        elif role == UserRoleEnum.GUARDIAN:
            fields |= {"phone_number", "contact_email", "job", "address"}
        if set(values) - fields:
            raise HTTPException(status_code=403, detail="One or more profile fields are read-only for this role")
        for field in ("firstname", "lastname"):
            if field in values:
                setattr(account, field, values[field].strip())
                if role == UserRoleEnum.GUARDIAN and account.guardian:
                    setattr(account.guardian, "first_name" if field == "firstname" else "last_name", values[field].strip())
        if role == UserRoleEnum.PRESIDENT and account.president:
            for field in ("school_name", "phone_number"):
                if field in values:
                    setattr(account.president, field, values[field].strip() or None)
        if role == UserRoleEnum.GUARDIAN and account.guardian:
            for field, target in (("phone_number", "phone_number"), ("contact_email", "email"), ("job", "job"), ("address", "address")):
                if field in values:
                    setattr(account.guardian, target, values[field].strip() or None)
    await db.commit()
    if isinstance(account, User):
        account = await _load_settings_user(db, account.id)
    return {"profile": _profile_payload(account)}


@authRouter.patch("/settings/preferences")
async def update_account_preferences(
    changes: SettingsPreferencesPatch,
    account=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    values = changes.model_dump(exclude_unset=True)
    if not values:
        raise HTTPException(status_code=422, detail="At least one preference is required")
    if "timezone" in values and values["timezone"] not in available_timezones():
        raise HTTPException(status_code=422, detail="Unknown timezone")
    if isinstance(account, Admin) and values.get("honorific") == "female":
        raise HTTPException(status_code=422, detail="Administrators and inspectors are addressed as « سيدي »")
    preference = await _get_account_preferences(db, account)
    if preference is None:
        preference = AccountPreference(user_id=account.id) if isinstance(account, User) else AccountPreference(admin_id=account.id)
        db.add(preference)
    for field, value in values.items():
        setattr(preference, field, value)
    await db.commit()
    return {"timezone": preference.timezone, "reduce_motion": preference.reduce_motion, "honorific": preference.honorific}


def _photo_owner(account: User | Admin) -> str:
    return f"admin-{account.id}" if isinstance(account, Admin) else f"user-{account.id}"


@authRouter.get("/settings/photo")
async def get_account_photo(
    account=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    preference = await _get_account_preferences(db, account)
    image_path = resolve_profile_image(preference.profile_image if preference else None)
    if image_path is None:
        # "No avatar" is a normal state: 204 keeps browser consoles free of 404 noise.
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    return FileResponse(image_path, media_type="image/webp", headers={"Cache-Control": "private, no-store"})


@authRouter.post("/settings/photo")
async def upload_account_photo(
    file: UploadFile = File(...),
    account=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Upload or replace the signed-in account's avatar (any role, including admins)."""
    contents = await read_profile_image_upload(file)
    try:
        stored_path = await run_in_threadpool(store_account_profile_image, contents, _photo_owner(account))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    preference = await _get_account_preferences(db, account)
    if preference is None:
        preference = AccountPreference(user_id=account.id) if isinstance(account, User) else AccountPreference(admin_id=account.id)
        db.add(preference)
    old_path = preference.profile_image
    preference.profile_image = stored_path
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        await run_in_threadpool(remove_profile_image, stored_path)
        raise
    await run_in_threadpool(remove_profile_image, old_path)
    return {"has_photo": True}


@authRouter.delete("/settings/photo", status_code=status.HTTP_204_NO_CONTENT)
async def delete_account_photo(
    account=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    preference = await _get_account_preferences(db, account)
    if preference is None or not preference.profile_image:
        return
    old_path = preference.profile_image
    preference.profile_image = None
    await db.commit()
    await run_in_threadpool(remove_profile_image, old_path)


@authRouter.post("/settings/password")
async def change_account_password(
    request: PasswordChangeRequest,
    response: Response,
    account=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    password_field = "password_hash" if isinstance(account, Admin) else "hashed_password"
    if not verify_password(request.current_password, getattr(account, password_field)):
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    if verify_password(request.new_password, getattr(account, password_field)):
        raise HTTPException(status_code=400, detail="New password must differ from the current password")
    setattr(account, password_field, get_password_hash(request.new_password))
    account.auth_version += 1
    await db.commit()

    if isinstance(account, Admin):
        token_data = {"sub": account.user, "admin_id": account.id, "role": "admin", "admin_role": account.role or "admin", "type": "admin", "ver": account.auth_version}
    else:
        token_data = {"email": account.email, "user_id": account.id, "role": account.role.value, "type": "user", "ver": account.auth_version}
    access_token = create_access_token(token_data, expires_delta=timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES))
    refresh_token_value = create_refresh_token(token_data)
    response.set_cookie(key="access_token", value=f"Bearer {access_token}", httponly=True, secure=not settings.DEBUG, samesite="lax", max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60)
    return {"access_token": access_token, "refresh_token": refresh_token_value, "token_type": "bearer"}
