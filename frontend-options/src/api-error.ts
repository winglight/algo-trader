import {admissionReasonLabel} from './admission-reasons';
export class ApiError extends Error {
  constructor(public code:string, message:string, public status:number) {super(admissionReasonLabel(code) ?? message);}
}

