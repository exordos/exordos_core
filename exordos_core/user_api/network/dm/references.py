#    Copyright 2025 Genesis Corporation.
#
#    All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.


from restalchemy.dm import filters as dm_filters

from exordos_core.common import exceptions as ex_exceptions


def validate_reference(project_id, model, ref, field: str, session=None) -> None:
    """Refuse a reference that reaches into another project, or nowhere.

    A cross-project citation would let a caller attach somebody else's
    object and block its owner's delete; a dangling one would compile to
    nothing while looking attached.
    """
    if not ref:
        return
    target = model.objects.get_one_or_none(
        filters={"uuid": dm_filters.EQ(ref)}, session=session
    )
    if target is None:
        raise ex_exceptions.ValidateException(
            err=f"{field} references {ref}, which does not exist"
        )
    if str(target.project_id) != str(project_id):
        raise ex_exceptions.ValidateException(
            err=f"{field} references {ref}, which belongs to another project"
        )
