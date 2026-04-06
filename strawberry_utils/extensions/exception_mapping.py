import dataclasses
import types
import typing as t

from collections.abc import Sequence

from strawberry.extensions import FieldExtension
from strawberry.extensions.field_extension import (
    SyncExtensionResolver,
    AsyncExtensionResolver,
)
from strawberry.types.base import StrawberryType
from strawberry.types.field import StrawberryField

DEFAULT_ERROR_CODE = 'invalid'
DEFAULT_ERROR_FIELD_NAME = '__all__'

Error = t.TypedDict('Error', {'message': str, 'code': str})
LegacyErrorEntry = t.TypedDict(
    'LegacyErrorEntry',
    {'messages': list[Error], 'field': str, 'payload': str | None},
)


@dataclasses.dataclass(frozen=True)
class NormalizedErrorMessage:
    message: str
    code: str


@dataclasses.dataclass(frozen=True)
class NormalizedError:
    field: str
    messages: list[NormalizedErrorMessage]
    payload: str | None = None


NormalizedErrorsMapper = t.Callable[[Sequence['NormalizedError']], object]
ErrorResponseFactory = t.Callable[[type[StrawberryType], object], object]
ExceptionNormalizer = t.Callable[[Exception], list['NormalizedError']]
WrapperValidator = t.Callable[['ExceptionWrapper'], None]


def normalize_graph_error_input(
    field_name: str = DEFAULT_ERROR_FIELD_NAME,
    message: str | None = None,
    code: str = DEFAULT_ERROR_CODE,
    errors: dict[str, list[Error]] | None = None,
    payload: str | None = None,
) -> list[NormalizedError]:
    normalized: list[NormalizedError] = []
    graph_errors = errors or {field_name: []}

    if message:
        graph_errors.setdefault(field_name, []).append({'message': message, 'code': code})

    for key, value in graph_errors.items():
        normalized.append(
            NormalizedError(
                field=key,
                payload=payload,
                messages=[
                    NormalizedErrorMessage(message=item['message'], code=item['code'])
                    for item in value
                ],
            )
        )

    return normalized


def normalized_to_legacy_errors(
    errors: Sequence[NormalizedError],
) -> list[LegacyErrorEntry]:
    return [
        {
            'field': item.field,
            'payload': item.payload,
            'messages': [
                {'message': msg.message, 'code': msg.code}
                for msg in item.messages
            ],
        }
        for item in errors
    ]


def default_error_response_factory(
    resolve_type: type[StrawberryType], errors: object
) -> object:
    return resolve_type(errors=errors)  # type: ignore


def _is_optional_list_type(type_hint: object) -> bool:
    if type_hint is None:
        return False

    origin = t.get_origin(type_hint)
    args = t.get_args(type_hint)

    if origin in (t.Union, types.UnionType):
        non_none_args = [arg for arg in args if arg is not type(None)]

        if len(non_none_args) != 1:
            return False

        return t.get_origin(non_none_args[0]) is list

    return origin is list


class ExceptionMappingException(Exception):
    pass


class ExceptionWrapper(t.NamedTuple):
    exc: type[Exception]
    code: str = DEFAULT_ERROR_CODE
    description: str | None = None
    normalizer: ExceptionNormalizer | None = None
    include_in_auto_docs: bool = True
    validate_config: WrapperValidator | None = None


class ExceptionMappingExtension(FieldExtension):
    """
    Automatically catches defined exceptions and returns them as standardized GraphQL
    errors.
    No exception receives implicit default handling; use ExceptionWrapper for custom
    normalizers, documentation visibility, and validation hooks.

    Example:

        @strawberry.type
        class ResponseType:
            errors: list[GraphResponseError] | None = None

        @strawberry.type
        class Mutation:
            @strawberry.mutation(
                extensions=[
                    ExceptionMappingExtension(
                        (FirstException,), # with default error code
                        (SecondException, 'code#1'), # with custom error code
                        (ThirdException, 'code#2', 'doc'), # with custom doc string
                        ExceptionWrapper(
                            APIValidationException,
                            normalizer=normalize_custom_validation,
                            include_in_auto_docs=False,
                            validate_config=validate_custom_validation_config,
                        ),
                    ),
                ]
            )
            async def update(self) -> ResponseType:
                return ResponseType(data=get_data())
    """

    expected_errors_type: object = list[dict[str, t.Any]] | None

    def __init__(
        self,
        *exceptions: tuple[type[Exception], str]
        | tuple[type[Exception]]
        | tuple[type[Exception], str, str]
        | ExceptionWrapper,
        normalized_errors_mapper: NormalizedErrorsMapper | None = None,
        error_response_factory: ErrorResponseFactory | None = None,
        expected_errors_type: object | None = None,
        strict_legacy_errors_type: bool = True,
    ) -> None:
        self.exceptions_map = {
            wrapper.exc: wrapper
            for wrapper in (
                self._to_exception_wrapper(item) for item in exceptions
            )
        }
        self.exceptions = tuple(self.exceptions_map.keys())
        self._resolve_type = None
        self.normalized_errors_mapper = (
            normalized_errors_mapper or normalized_to_legacy_errors
        )
        self.error_response_factory = (
            error_response_factory or default_error_response_factory
        )
        self.expected_errors_type = expected_errors_type
        self.strict_legacy_errors_type = strict_legacy_errors_type

        for wrapper in self.exceptions_map.values():
            if wrapper.validate_config:
                wrapper.validate_config(wrapper)

    def _to_exception_wrapper(
        self,
        entry: tuple[type[Exception], str]
        | tuple[type[Exception]]
        | tuple[type[Exception], str, str]
        | ExceptionWrapper,
    ) -> ExceptionWrapper:
        return entry if isinstance(entry, ExceptionWrapper) else ExceptionWrapper(*entry)

    def _get_exception_wrapper(self, exc: Exception) -> ExceptionWrapper | None:
        wrapper = self.exceptions_map.get(type(exc))
        if wrapper is not None:
            return wrapper

        for exc_type, mapped_wrapper in self.exceptions_map.items():
            if isinstance(exc, exc_type):
                return mapped_wrapper

        return None

    @property
    def resolve_type(self) -> type[StrawberryType]:
        if not self._resolve_type:
            raise ExceptionMappingException("Return type is not provided.")

        return self._resolve_type

    def _create_error_response(self, exc: Exception) -> object:
        errors = self._normalize_exception(exc)
        mapped_errors = self.normalized_errors_mapper(errors)
        return self.error_response_factory(self.resolve_type, mapped_errors)

    def _normalize_exception(self, exc: Exception) -> list[NormalizedError]:
        wrapper = self._get_exception_wrapper(exc)
        if wrapper and wrapper.normalizer:
            return wrapper.normalizer(exc)

        code = getattr(wrapper, 'code', DEFAULT_ERROR_CODE)
        return normalize_graph_error_input(
            message=str(exc),
            code=code,
        )

    def apply_resolve_type(self, field: StrawberryField) -> None:
        resolve_type = field.type

        if isinstance(resolve_type, StrawberryType):
            raise ExceptionMappingException(
                f"The return type '{resolve_type}' must be a subclass of "
                "'StrawberryType'."
            )

        errors_hint = t.get_type_hints(field.type).get('errors')

        if self.expected_errors_type is not None:
            if errors_hint != self.expected_errors_type:
                raise ExceptionMappingException(
                    f"{resolve_type} must have an 'errors' property of type "
                    f"{self.expected_errors_type}."
                )
        elif self.strict_legacy_errors_type and not _is_optional_list_type(errors_hint):
            raise ExceptionMappingException(
                f"{resolve_type} must have an 'errors' property typed as "
                "optional list (e.g. list[ErrorType] | None)."
            )

        self._resolve_type = resolve_type  # type: ignore

    def apply_description(self, field: StrawberryField) -> None:
        lines = [field.description or '', "\n**Auto Errors:**\n"]

        for exc_wrapper in self.exceptions_map.values():
            if not exc_wrapper.include_in_auto_docs:
                continue

            doc = (
                exc_wrapper.description
                or exc_wrapper.exc.__doc__
                or exc_wrapper.exc.__name__
            )
            lines.append(f'`{exc_wrapper.code}` - {doc}')

        field.description = '\n'.join(lines)

    def apply(self, field: StrawberryField) -> None:
        self.apply_resolve_type(field)
        self.apply_description(field)

    async def resolve_async(
        self, next_: AsyncExtensionResolver, *args: object, **kwargs: object
    ) -> object:
        try:
            return await next_(*args, **kwargs)
        except self.exceptions as e:
            return self._create_error_response(e)

    def resolve(
        self, next_: SyncExtensionResolver, *args: object, **kwargs: object
    ) -> object:
        try:
            return next_(*args, **kwargs)
        except self.exceptions as e:
            return self._create_error_response(e)
