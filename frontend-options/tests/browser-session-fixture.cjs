const assert=require('node:assert/strict');
// Model a valid HttpOnly-cookie session without persisting access or passwords.
exports.installSession=token=>{
 let transport=globalThis.fetch;
 Object.defineProperty(globalThis,'fetch',{configurable:true,
  set(value){transport=value;},
  get(){return async(url,options)=>{
   if(url==='/api/auth/refresh'){
    assert.equal(options.method,'POST');assert.equal(options.credentials,'include');
    assert.equal(options.headers['X-ATI-CSRF'],'1');assert.deepEqual(JSON.parse(options.body),{});
    return Response.json({access_token:token,expires_in:300});
   }
   return transport(url,options);
  };}
 });
};
