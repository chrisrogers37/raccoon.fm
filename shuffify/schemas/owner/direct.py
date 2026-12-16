"""Desired visibility and an exact one-off playlist shuffle. No client-supplied track IDs."""

from pydantic import Field, model_validator

from shuffify.schemas.owner.library import PlaylistRef
from shuffify.schemas.owner.routines import PublicModel
from shuffify.schemas.owner.settings import Algorithm, ShuffleOptions
from shuffify.schemas.requests import ShuffleRequest


class VisibilityPreview(PublicModel):
    playlist_ref: PlaylistRef
    public: bool


class ShufflePreview(PublicModel):
    playlist_ref: PlaylistRef
    algorithm_name: Algorithm = ShuffleRequest.model_fields["algorithm"].default
    algorithm_params: ShuffleOptions = Field(default_factory=ShuffleOptions)

    @model_validator(mode="after")
    def declared_options(self):
        self.normalized_params()
        return self

    def normalized_params(self):
        supplied = self.algorithm_params.model_dump(exclude_unset=True)
        request = ShuffleRequest.model_validate({"algorithm": self.algorithm_name, **supplied}, strict=True)
        options = request.get_algorithm_params()
        if not supplied.keys() <= options.keys():
            raise ValueError("Choose only options supported by the selected algorithm")
        return options
